from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import Cart, CartItem, Dish, Restaurant, User
from app.services.catalog_service import get_user_delivery_location
from app.services.eta_service import calculate_eta
from app.services.policy_engine import (
    PolicyError,
    get_dish_block_reasons,
    is_restaurant_accepting_orders,
    validate_budget,
    validate_dish_for_user,
    validate_restaurant_open,
    validate_same_city,
)

MAX_ITEM_QUANTITY = 50


def get_or_create_active_cart(db: Session, user: User) -> Cart:
    cart = db.scalars(
        select(Cart).where(Cart.user_id == user.id, Cart.status == "ACTIVE")
    ).first()
    if cart is None:
        cart = Cart(user_id=user.id, status="ACTIVE", version=1)
        db.add(cart)
        db.commit()
        db.refresh(cart)
    return cart


def serialize_cart(db: Session, user: User, cart: Cart) -> dict[str, Any]:
    items = db.scalars(
        select(CartItem).where(CartItem.cart_id == cart.id).order_by(CartItem.id.asc())
    ).all()

    if not items:
        return {
            "cart_id": cart.id,
            "version": cart.version,
            "restaurant": None,
            "items": [],
            "item_count": 0,
            "total": 0,
            "eta_minutes": None,
            "exceeds_high_value_threshold": False,
            "high_value_threshold": settings.high_value_order_threshold,
            "exceeds_profile_budget": False,
            "profile_budget": user.default_budget,
            "active_budget": cart.active_budget,
            "effective_budget": cart.active_budget if cart.active_budget is not None else user.default_budget,
            "policy_warnings": [],
        }

    restaurant = db.get(Restaurant, cart.restaurant_id) if cart.restaurant_id else None
    _, user_lat, user_lng = get_user_delivery_location(db, user)
    travel_minutes = 0
    dist_km = 0.0
    if restaurant is not None:
        dist_km, travel_minutes, _ = calculate_eta(
            0, restaurant.lat, restaurant.lng, user_lat, user_lng
        )

    warnings: list[str] = []
    if restaurant is not None:
        if restaurant.city.lower() != user.city.lower():
            warnings.append(
                f"{restaurant.name} ({restaurant.id}) is in {restaurant.city}, "
                f"outside your delivery city ({user.city})."
            )
        if not is_restaurant_accepting_orders(restaurant):
            warnings.append(
                f"{restaurant.name} ({restaurant.id}) is currently closed and cannot accept orders."
            )

    dish_ids = [item.dish_id for item in items]
    dishes = {
        d.id: d for d in db.scalars(select(Dish).where(Dish.id.in_(dish_ids))).all()
    }

    serialized_items: list[dict[str, Any]] = []
    total = 0
    max_prep = 0
    item_count = 0

    for item in items:
        dish = dishes.get(item.dish_id)
        if dish is None:
            warnings.append(f"Dish {item.dish_id} is no longer available.")
            continue
        # Always compute display & validation against authoritative live DB price
        line_total = dish.price * item.quantity
        total += line_total
        item_count += item.quantity
        max_prep = max(max_prep, dish.prep_minutes)

        reasons = get_dish_block_reasons(dish, user)
        if reasons:
            warnings.append(f"{dish.name} ({dish.id}): {'; '.join(reasons)}")

        serialized_items.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": bool(dish.jain_friendly),
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
                "quantity": item.quantity,
                "unit_price": dish.price,
                "line_total": line_total,
                "prep_minutes": dish.prep_minutes,
            }
        )

    exceeds_high_value = total > settings.high_value_order_threshold
    exceeds_budget = bool(user.default_budget is not None and total > user.default_budget)
    if cart.active_budget is not None and total > cart.active_budget:
        warnings.append(
            f"Cart total (₹{total}) exceeds your active budget limit of ₹{cart.active_budget}."
        )

    return {
        "cart_id": cart.id,
        "version": cart.version,
        "restaurant": (
            {
                "id": restaurant.id,
                "name": restaurant.name,
                "city": restaurant.city,
                "cuisine": restaurant.cuisine,
                "is_open": bool(restaurant.is_open),
                "open_hours": restaurant.open_hours,
                "distance_km": dist_km,
                "travel_minutes": travel_minutes,
            }
            if restaurant is not None
            else None
        ),
        "items": serialized_items,
        "item_count": item_count,
        "total": total,
        "eta_minutes": (max_prep + travel_minutes) if serialized_items else None,
        "exceeds_high_value_threshold": exceeds_high_value,
        "high_value_threshold": settings.high_value_order_threshold,
        "exceeds_profile_budget": exceeds_budget,
        "profile_budget": user.default_budget,
        "active_budget": cart.active_budget,
        "effective_budget": cart.active_budget if cart.active_budget is not None else user.default_budget,
        "policy_warnings": warnings,
    }


def view_cart(db: Session, user: User) -> dict[str, Any]:
    cart = get_or_create_active_cart(db, user)
    return serialize_cart(db, user, cart)


def _effective_stricter_budget(current: int | None, requested: int | None) -> int | None:
    if requested is not None and requested <= 0:
        raise PolicyError(
            code="INVALID_BUDGET",
            message="Budget limit must be a positive integer.",
            http_status=422,
        )
    if current is None:
        return requested
    if requested is None:
        return current
    # Never allow a mutation call to silently loosen an active hard budget.
    return min(current, requested)


def _projected_cart_total(
    db: Session,
    existing_items: list[CartItem],
    *,
    replace_dish_id: str | None = None,
    replace_qty: int = 0,
    replace_unit_price: int = 0,
) -> int:
    dish_ids = [ci.dish_id for ci in existing_items]
    dishes = (
        {d.id: d for d in db.scalars(select(Dish).where(Dish.id.in_(dish_ids))).all()}
        if dish_ids
        else {}
    )
    total = 0
    seen = False
    for ci in existing_items:
        dish = dishes.get(ci.dish_id)
        price = dish.price if dish is not None else ci.unit_price
        if replace_dish_id is not None and ci.dish_id == replace_dish_id:
            total += replace_unit_price * replace_qty
            seen = True
        else:
            total += price * ci.quantity
    if replace_dish_id is not None and not seen and replace_qty > 0:
        total += replace_unit_price * replace_qty
    return total


def add_to_cart(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int = 1,
    jain_only: bool = False,
    max_total: int | None = None,
) -> dict[str, Any]:
    if quantity < 1 or quantity > MAX_ITEM_QUANTITY:
        raise PolicyError(
            code="INVALID_QUANTITY",
            message=f"Quantity must be between 1 and {MAX_ITEM_QUANTITY}.",
            http_status=422,
        )

    dish = db.get(Dish, dish_id.strip().upper())
    if dish is None:
        raise PolicyError(
            code="DISH_NOT_FOUND",
            message=f"Dish '{dish_id}' not found.",
            http_status=404,
            details={"dish_id": dish_id},
        )

    restaurant = db.get(Restaurant, dish.restaurant_id)
    if restaurant is None:
        raise PolicyError(
            code="RESTAURANT_NOT_FOUND",
            message=f"Restaurant '{dish.restaurant_id}' not found.",
            http_status=404,
        )

    # Hard backend policy checks (never bypassed even via direct MCP calls)
    validate_same_city(restaurant, user)
    validate_restaurant_open(restaurant)
    validate_dish_for_user(dish, user, jain_only=jain_only)

    cart = get_or_create_active_cart(db, user)
    existing_items = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).all()

    if existing_items and cart.restaurant_id and cart.restaurant_id != restaurant.id:
        current_rest = db.get(Restaurant, cart.restaurant_id)
        current_name = current_rest.name if current_rest else cart.restaurant_id
        raise PolicyError(
            code="DIFFERENT_RESTAURANT",
            message=(
                f"Your cart currently has items from {current_name} ({cart.restaurant_id}). "
                f"Clear the cart or remove those items before adding from {restaurant.name} ({restaurant.id})."
            ),
            http_status=409,
            details={
                "current_restaurant_id": cart.restaurant_id,
                "requested_restaurant_id": restaurant.id,
            },
        )

    effective_budget = _effective_stricter_budget(cart.active_budget, max_total)
    existing = next((ci for ci in existing_items if ci.dish_id == dish.id), None)
    new_qty = (existing.quantity + quantity) if existing is not None else quantity
    if new_qty > MAX_ITEM_QUANTITY:
        raise PolicyError(
            code="INVALID_QUANTITY",
            message=f"Total quantity per dish cannot exceed {MAX_ITEM_QUANTITY}.",
            http_status=422,
        )

    projected = _projected_cart_total(
        db,
        existing_items,
        replace_dish_id=dish.id,
        replace_qty=new_qty,
        replace_unit_price=dish.price,
    )
    validate_budget(projected, effective_budget, context="cart")

    cart.active_budget = effective_budget
    cart.restaurant_id = restaurant.id
    if existing is not None:
        existing.quantity = new_qty
        existing.unit_price = dish.price
    else:
        db.add(
            CartItem(
                cart_id=cart.id,
                dish_id=dish.id,
                quantity=quantity,
                unit_price=dish.price,
            )
        )

    cart.version += 1
    db.commit()
    db.refresh(cart)
    return serialize_cart(db, user, cart)


def update_cart_item(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int,
    max_total: int | None = None,
) -> dict[str, Any]:
    if quantity < 0 or quantity > MAX_ITEM_QUANTITY:
        raise PolicyError(
            code="INVALID_QUANTITY",
            message=f"Quantity must be between 0 and {MAX_ITEM_QUANTITY}.",
            http_status=422,
        )

    cart = get_or_create_active_cart(db, user)
    normalized_id = dish_id.strip().upper()
    existing_items = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).all()
    item = next((ci for ci in existing_items if ci.dish_id == normalized_id), None)
    if item is None:
        raise PolicyError(
            code="ITEM_NOT_IN_CART",
            message=f"Dish '{dish_id}' is not in your cart.",
            http_status=404,
            details={"dish_id": normalized_id},
        )

    if quantity == 0:
        db.delete(item)
        db.flush()
        remaining = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).first()
        if remaining is None:
            cart.restaurant_id = None
            # Intentionally preserve cart.active_budget across dish swaps!
    else:
        dish = db.get(Dish, normalized_id)
        if dish is None:
            raise PolicyError(code="DISH_NOT_FOUND", message=f"Dish '{dish_id}' not found.", http_status=404)
        restaurant = db.get(Restaurant, dish.restaurant_id)
        if restaurant is None:
            raise PolicyError(code="RESTAURANT_NOT_FOUND", message="Restaurant not found.", http_status=404)
        validate_same_city(restaurant, user)
        validate_restaurant_open(restaurant)
        validate_dish_for_user(dish, user)

        effective_budget = _effective_stricter_budget(cart.active_budget, max_total)
        projected = _projected_cart_total(
            db,
            existing_items,
            replace_dish_id=dish.id,
            replace_qty=quantity,
            replace_unit_price=dish.price,
        )
        validate_budget(projected, effective_budget, context="cart")
        cart.active_budget = effective_budget
        item.quantity = quantity
        item.unit_price = dish.price

    cart.version += 1
    db.commit()
    db.refresh(cart)
    return serialize_cart(db, user, cart)


def set_cart_budget(
    db: Session,
    user: User,
    active_budget: int | None,
) -> dict[str, Any]:
    """Explicitly set or clear the active request budget on the user's cart."""
    cart = get_or_create_active_cart(db, user)
    if active_budget is not None:
        if active_budget <= 0:
            raise PolicyError(
                code="INVALID_BUDGET",
                message="Budget limit must be a positive integer.",
                http_status=422,
            )
        existing_items = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).all()
        if existing_items:
            current_total = _projected_cart_total(db, existing_items)
            validate_budget(current_total, active_budget, context="cart")
    cart.active_budget = active_budget
    cart.version += 1
    db.commit()
    db.refresh(cart)
    return serialize_cart(db, user, cart)


def remove_from_cart(db: Session, user: User, dish_id: str) -> dict[str, Any]:
    return update_cart_item(db, user, dish_id, 0)


def clear_cart(db: Session, user: User) -> dict[str, Any]:
    cart = get_or_create_active_cart(db, user)
    items = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).all()
    for item in items:
        db.delete(item)
    cart.restaurant_id = None
    cart.active_budget = None
    cart.version += 1
    db.commit()
    db.refresh(cart)
    return serialize_cart(db, user, cart)
