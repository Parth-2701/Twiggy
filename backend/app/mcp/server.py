from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from app.config import settings
from app.database.connection import SessionLocal
from app.mcp.authentication import MCPBearerAuthMiddleware, get_authenticated_user
from app.services import cart_service, catalog_service, order_service
from app.services.policy_engine import PolicyError


def _raise_tool_error(exc: PolicyError) -> None:
    raise ToolError(
        json.dumps(
            {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        )
    )


def _build_transport_security() -> TransportSecuritySettings:
    raw_hosts = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    allowed_hosts: list[str] = []
    for host in raw_hosts:
        allowed_hosts.append(host)
        if ":" not in host and not host.endswith("*"):
            allowed_hosts.append(f"{host}:*")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        # Bearer-token authenticated API clients (Claude, Cursor, Inspector, evals)
        # do not consistently send browser Origin headers.
        validate_origin=False,
    )


# --- Typed Output Schemas ---


class SearchRestaurantsOutput(BaseModel):
    city: str
    count: int
    returned: int = 0
    restaurants: list[dict[str, Any]]
    applied_filters: dict[str, Any]


class GetMenuOutput(BaseModel):
    restaurant: dict[str, Any]
    notices: list[str]
    allergen_disclaimer: str
    safe_only: bool
    total_dishes: int
    blocked_by_profile_count: int
    returned_dishes: int
    dishes: list[dict[str, Any]]


class CartOutput(BaseModel):
    cart_id: str
    version: int
    restaurant: dict[str, Any] | None
    items: list[dict[str, Any]]
    item_count: int
    total: int
    eta_minutes: int | None
    exceeds_high_value_threshold: bool
    high_value_threshold: int
    exceeds_profile_budget: bool
    profile_budget: int | None
    active_budget: int | None = None
    effective_budget: int | None = None
    policy_warnings: list[str]


class PreviewOrderOutput(BaseModel):
    confirmation_id: str
    expires_at: str
    ttl_seconds: int
    restaurant: dict[str, Any]
    items: list[dict[str, Any]]
    total: int
    profile_budget: int | None = None
    exceeds_profile_budget: bool = False
    profile_budget_warning: str | None = None
    active_budget: int | None = None
    eta_minutes: int
    delivery_address: dict[str, Any]
    requires_high_value_ack: bool
    high_value_threshold: int
    high_value_warning: str | None


class HighValueAckOutput(BaseModel):
    confirmation_id: str
    total: int
    requires_high_value_ack: bool
    high_value_acknowledged: bool
    acknowledged_at: str


class OrderOutput(BaseModel):
    order_id: str
    status: str
    can_cancel: bool
    total: int
    eta_minutes: int
    restaurant: dict[str, Any]
    delivery_address: dict[str, Any]
    items: list[dict[str, Any]]
    placed_at: str
    updated_at: str
    status_history: list[dict[str, Any]]


class PreferencesOutput(BaseModel):
    has_history: bool
    completed_order_count: int
    restaurant_filter: str | None
    favorite_restaurants: list[dict[str, Any]]
    favorite_dishes: list[dict[str, Any]]
    favorite_cuisines: list[dict[str, Any]]
    avg_spice_level: float | None
    message: str


# --- MCP Server Definition (official MCP Python SDK v2) ---

def _register_tools(server: MCPServer) -> None:
    @server.tool()
    def search_restaurants(
        cuisine: str | None = Field(default=None, description="Cuisine filter, e.g. 'South Indian', 'Biryani', 'Desserts'"),
        query: str | None = Field(default=None, description="Keyword matching restaurant name, cuisine, or safe dish name"),
        dish_query: str | None = Field(default=None, description="Filter to restaurants serving a safe dish matching this name"),
        min_rating: float | None = Field(default=None, ge=0, le=5, description="Minimum restaurant rating (0-5)"),
        max_price_band: int | None = Field(default=None, ge=1, le=4, description="Maximum price band (1-4)"),
        max_dish_price: int | None = Field(default=None, gt=0, description="Maximum dish price in INR"),
        veg_only: bool = Field(default=False, description="Require strictly vegetarian dishes"),
        jain_only: bool = Field(default=False, description="Require strictly Jain-friendly vegetarian dishes"),
        min_spice: int | None = Field(default=None, ge=0, le=5, description="Minimum dish spice level (0-5)"),
        max_spice: int | None = Field(default=None, ge=0, le=5, description="Maximum dish spice level (0-5)"),
        max_eta: int | None = Field(default=None, gt=0, description="Maximum delivery ETA in minutes"),
        include_closed: bool = Field(default=False, description="Include closed restaurants (read-only status check)"),
        limit: int = Field(default=10, ge=1, le=25, description="Max restaurants to return"),
    ) -> SearchRestaurantsOutput:
        """Search open restaurants in the authenticated user's city applying diet, allergen, price, spice, and ETA filters."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = catalog_service.search_restaurants(
                    db,
                    user,
                    city=None,
                    cuisine=cuisine,
                    query=query,
                    dish_query=dish_query,
                    min_rating=min_rating,
                    max_price_band=max_price_band,
                    max_dish_price=max_dish_price,
                    veg_only=veg_only,
                    jain_only=jain_only,
                    min_spice=min_spice,
                    max_spice=max_spice,
                    max_eta=max_eta,
                    include_closed=include_closed,
                    enforce_user_city=True,
                    limit=limit,
                )
                return SearchRestaurantsOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def get_menu(
        restaurant_id: str = Field(description="Exact restaurant ID, e.g. 'R001'"),
        safe_only: bool = Field(default=True, description="Filter out dishes violating user diet/allergens"),
        veg_only: bool = Field(default=False, description="Filter to vegetarian dishes"),
        jain_only: bool = Field(default=False, description="Filter to Jain-friendly vegetarian dishes"),
        max_price: int | None = Field(default=None, gt=0, description="Maximum dish price in INR"),
        min_spice: int | None = Field(default=None, ge=0, le=5, description="Minimum spice level (0-5)"),
        max_spice: int | None = Field(default=None, ge=0, le=5, description="Maximum spice level (0-5)"),
        max_eta: int | None = Field(default=None, gt=0, description="Maximum delivery ETA in minutes"),
        dish_query: str | None = Field(default=None, description="Substring match on dish name"),
    ) -> GetMenuOutput:
        """Retrieve a restaurant's menu with prices, spice levels, Jain flags, allergens, and computed delivery ETA."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = catalog_service.get_menu(
                    db,
                    user,
                    restaurant_id=restaurant_id,
                    safe_only=safe_only,
                    veg_only=veg_only,
                    jain_only=jain_only,
                    max_price=max_price,
                    min_spice=min_spice,
                    max_spice=max_spice,
                    max_eta=max_eta,
                    dish_query=dish_query,
                )
                return GetMenuOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def add_to_cart(
        dish_id: str = Field(description="Exact dish ID, e.g. 'D0001'"),
        quantity: int = Field(default=1, ge=1, le=50, description="Number of units to add"),
        jain_only: bool = Field(default=False, description="Enforce Jain-friendly vegetarian validation for this addition"),
        max_total: int | None = Field(default=None, gt=0, description="Optional hard aggregate cart budget limit in INR (persisted across subsequent edits)"),
    ) -> CartOutput:
        """Add a dish to the authenticated user's cart. Backend enforces city, open-restaurant, diet, allergen, and active aggregate budget rules."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = cart_service.add_to_cart(
                    db,
                    user,
                    dish_id=dish_id,
                    quantity=quantity,
                    jain_only=jain_only,
                    max_total=max_total,
                )
                return CartOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def update_cart_item(
        dish_id: str = Field(description="Exact dish ID already in the cart"),
        quantity: int = Field(ge=0, le=50, description="New quantity (0 removes the item)"),
        max_total: int | None = Field(default=None, gt=0, description="Optional hard aggregate cart budget limit in INR (cannot loosen an existing active budget)"),
    ) -> CartOutput:
        """Update the quantity of an existing dish in the user's cart (0 removes it)."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = cart_service.update_cart_item(
                    db, user, dish_id=dish_id, quantity=quantity, max_total=max_total
                )
                return CartOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def remove_from_cart(
        dish_id: str = Field(description="Exact dish ID to remove from the cart"),
    ) -> CartOutput:
        """Remove a dish from the authenticated user's cart."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = cart_service.remove_from_cart(db, user, dish_id=dish_id)
                return CartOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def clear_cart() -> CartOutput:
        """Remove all items from the authenticated user's cart (useful before switching restaurants)."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = cart_service.clear_cart(db, user)
                return CartOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def view_cart() -> CartOutput:
        """View the authenticated user's current cart, totals, ETA, and any policy warnings."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = cart_service.view_cart(db, user)
                return CartOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def preview_order() -> PreviewOrderOutput:
        """Re-validate the cart and generate a single-use, expiring confirmation_id required by place_order."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.preview_order(db, user)
                return PreviewOrderOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def acknowledge_high_value_order(
        confirmation_id: str = Field(description="Confirmation ID from preview_order for an order above ₹2,000"),
    ) -> HighValueAckOutput:
        """Record explicit user re-confirmation for a high-value order (> ₹2,000) before calling place_order."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.acknowledge_high_value_order(
                    db, user, confirmation_id=confirmation_id
                )
                return HighValueAckOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def place_order(
        confirmation_id: str = Field(description="Valid, unexpired, unused confirmation_id from preview_order"),
    ) -> OrderOutput:
        """Place an order atomically using a valid confirmation_id. Re-validates all safety rules server-side."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.place_order(db, user, confirmation_id=confirmation_id)
                return OrderOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def track_order(
        order_id: str = Field(description="Order ID returned by place_order"),
    ) -> OrderOutput:
        """Track the authenticated user's order status and lifecycle event history."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.track_order(db, user, order_id=order_id)
                return OrderOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def cancel_order(
        order_id: str = Field(description="Order ID to cancel (only eligible in PLACED or ACCEPTED status)"),
    ) -> OrderOutput:
        """Cancel an eligible order belonging to the authenticated user."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.cancel_order(db, user, order_id=order_id)
                return OrderOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)

    @server.tool()
    def get_past_preferences(
        restaurant_query: str | None = Field(default=None, description="Optional restaurant name or ID filter, e.g. 'Chaat Hub' or 'R001'"),
        max_price: int | None = Field(default=None, gt=0, description="Optional maximum dish price filter in INR"),
        max_eta: int | None = Field(default=None, gt=0, description="Optional maximum delivery ETA in minutes"),
        limit: int = Field(default=5, ge=1, le=20, description="Max favorite restaurants/dishes to return"),
    ) -> PreferencesOutput:
        """Retrieve the authenticated user's recurring restaurants, dishes, and preferences from past non-cancelled orders, revalidated against live safety/availability rules."""
        with SessionLocal() as db:
            user = get_authenticated_user(db)
            try:
                result = order_service.get_user_preferences(
                    db,
                    user,
                    restaurant_query=restaurant_query,
                    max_price=max_price,
                    max_eta=max_eta,
                    limit=limit,
                )
                return PreferencesOutput(**result)
            except PolicyError as exc:
                _raise_tool_error(exc)


def build_mcp_server() -> MCPServer:
    server = MCPServer(
        name="Twiggy Genie",
        version="0.3.0",
        instructions=(
            "Authenticated food-commerce tools for Twiggy. User identity, city, diet, "
            "allergens, and delivery address are enforced server-side from the Bearer token. "
            "Always preview orders and obtain explicit user approval before calling place_order. "
            "Orders above the high-value threshold require acknowledge_high_value_order first."
        ),
    )
    _register_tools(server)
    return server


def create_mcp_asgi_app(server: MCPServer):
    raw_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=_build_transport_security(),
    )
    return MCPBearerAuthMiddleware(raw_app)
