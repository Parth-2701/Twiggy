from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import (
    Cart,
    CartItem,
    Dish,
    Order,
    OrderConfirmation,
    OrderItem,
    OrderStatusEvent,
    Restaurant,
    User,
)
from app.security import ensure_utc, utcnow
from app.services.cart_service import get_or_create_active_cart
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

ORDER_LIFECYCLE = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
CANCELLABLE_STATUSES = {"PLACED", "ACCEPTED"}


def _compute_snapshot_hash(
    *,
    cart_id: str,
    restaurant_id: str,
    item_tuples: list[tuple[str, int, int]],
    address_text: str,
    lat: float,
    lng: float,
) -> str:
    payload = {
        "cart_id": cart_id,
        "restaurant_id": restaurant_id,
        "items": sorted(item_tuples, key=lambda x: x[0]),
        "address": address_text,
        "lat": round(lat, 6),
        "lng": round(lng, 6),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_cart_snapshot(
    db: Session,
    user: User,
    cart: Cart,
) -> tuple[Restaurant, list[tuple[CartItem, Dish]], int, int, dict[str, Any], str]:
    items = db.scalars(
        select(CartItem).where(CartItem.cart_id == cart.id).order_by(CartItem.dish_id.asc())
    ).all()
    if not items or not cart.restaurant_id:
        raise PolicyError(
            code="EMPTY_CART",
            message="Your cart is empty. Add at least one dish before previewing or placing an order.",
            http_status=400,
        )

    restaurant = db.get(Restaurant, cart.restaurant_id)
    if restaurant is None:
        raise PolicyError(
            code="RESTAURANT_NOT_FOUND",
            message=f"Restaurant '{cart.restaurant_id}' no longer exists.",
            http_status=404,
        )

    validate_same_city(restaurant, user)
    validate_restaurant_open(restaurant)

    address_text, user_lat, user_lng = get_user_delivery_location(db, user)
    paired: list[tuple[CartItem, Dish]] = []
    item_tuples: list[tuple[str, int, int]] = []
    total = 0
    max_prep = 0

    for item in items:
        dish = db.get(Dish, item.dish_id)
        if dish is None:
            raise PolicyError(
                code="DISH_NOT_FOUND",
                message=f"Dish '{item.dish_id}' is no longer available.",
                http_status=404,
            )
        if dish.restaurant_id != restaurant.id:
            raise PolicyError(
                code="CART_INCONSISTENT",
                message="Cart contains dishes from multiple restaurants.",
                http_status=409,
            )
        validate_dish_for_user(dish, user)
        paired.append((item, dish))
        item_tuples.append((dish.id, item.quantity, dish.price))
        total += dish.price * item.quantity
        max_prep = max(max_prep, dish.prep_minutes)

    # Hard-enforce any active request-scoped aggregate budget at checkout
    validate_budget(total, cart.active_budget, context="order")

    _, _, eta_minutes = calculate_eta(max_prep, restaurant.lat, restaurant.lng, user_lat, user_lng)
    address_snapshot = {
        "address": address_text,
        "city": user.city,
        "latitude": user_lat,
        "longitude": user_lng,
    }
    snap_hash = _compute_snapshot_hash(
        cart_id=cart.id,
        restaurant_id=restaurant.id,
        item_tuples=item_tuples,
        address_text=address_text,
        lat=user_lat,
        lng=user_lng,
    )
    return restaurant, paired, total, eta_minutes, address_snapshot, snap_hash


def preview_order(db: Session, user: User) -> dict[str, Any]:
    cart = get_or_create_active_cart(db, user)
    restaurant, paired, total, eta_minutes, address_snapshot, snap_hash = _validate_cart_snapshot(
        db, user, cart
    )

    now = utcnow()
    expires_at = now + timedelta(seconds=settings.order_confirmation_ttl_seconds)
    requires_high_value_ack = total > settings.high_value_order_threshold
    exceeds_profile_budget = bool(user.default_budget is not None and total > user.default_budget)
    confirmation_id = f"conf_{secrets.token_urlsafe(18)}"

    confirmation = OrderConfirmation(
        confirmation_id=confirmation_id,
        user_id=user.id,
        cart_id=cart.id,
        cart_snapshot_hash=snap_hash,
        total=total,
        requires_high_value_ack=requires_high_value_ack,
        high_value_acknowledged_at=None,
        requires_budget_ack=exceeds_profile_budget,
        budget_acknowledged_at=None,
        expires_at=expires_at,
        used_at=None,
        created_at=now,
    )
    db.add(confirmation)
    db.commit()

    return {
        "confirmation_id": confirmation_id,
        "expires_at": expires_at.isoformat(),
        "ttl_seconds": settings.order_confirmation_ttl_seconds,
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
        },
        "items": [
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": item.quantity,
                "unit_price": dish.price,
                "line_total": dish.price * item.quantity,
                "veg_type": dish.veg_type,
                "jain_friendly": bool(dish.jain_friendly),
                "allergens": list(dish.allergens or []),
            }
            for item, dish in paired
        ],
        "total": total,
        "profile_budget": user.default_budget,
        "exceeds_profile_budget": exceeds_profile_budget,
        "requires_budget_ack": exceeds_profile_budget,
        "profile_budget_warning": (
            f"This order total (₹{total}) exceeds your default profile budget of ₹{user.default_budget}."
            if exceeds_profile_budget
            else None
        ),
        "active_budget": cart.active_budget,
        "eta_minutes": eta_minutes,
        "delivery_address": address_snapshot,
        "requires_high_value_ack": requires_high_value_ack,
        "high_value_threshold": settings.high_value_order_threshold,
        "high_value_warning": (
            f"This order total (₹{total}) exceeds ₹{settings.high_value_order_threshold}. "
            "Explicit high-value acknowledgement is required before placing the order."
            if requires_high_value_ack
            else None
        ),
    }


def _get_confirmation_for_update(
    db: Session, confirmation_id: str
) -> OrderConfirmation | None:
    stmt = select(OrderConfirmation).where(
        OrderConfirmation.confirmation_id == confirmation_id.strip()
    )
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    if dialect_name == "postgresql":
        stmt = stmt.with_for_update()
    return db.scalars(stmt).first()


def acknowledge_high_value_order(
    db: Session, user: User, confirmation_id: str
) -> dict[str, Any]:
    conf = _get_confirmation_for_update(db, confirmation_id)
    if conf is None or conf.user_id != user.id:
        raise PolicyError(
            code="INVALID_CONFIRMATION",
            message="Confirmation ID is invalid or does not belong to you.",
            http_status=400,
        )
    if conf.used_at is not None:
        raise PolicyError(
            code="CONFIRMATION_ALREADY_USED",
            message="This confirmation ID has already been used.",
            http_status=409,
        )
    now = utcnow()
    if ensure_utc(conf.expires_at) < now:
        raise PolicyError(
            code="CONFIRMATION_EXPIRED",
            message="This confirmation ID has expired. Please preview your order again.",
            http_status=409,
        )

    cart = db.get(Cart, conf.cart_id)
    if cart is None or cart.user_id != user.id or cart.status != "ACTIVE":
        raise PolicyError(
            code="CART_MODIFIED_AFTER_PREVIEW",
            message="The cart associated with this confirmation is no longer active.",
            http_status=409,
        )

    _, _, live_total, _, _, live_hash = _validate_cart_snapshot(db, user, cart)
    if live_hash != conf.cart_snapshot_hash or live_total != conf.total:
        raise PolicyError(
            code="CART_MODIFIED_AFTER_PREVIEW",
            message="Your cart or address changed after preview. Please preview the order again.",
            http_status=409,
        )

    changed = False
    if conf.requires_high_value_ack or not conf.requires_budget_ack:
        if conf.high_value_acknowledged_at is None:
            conf.high_value_acknowledged_at = now
            changed = True
    if conf.requires_budget_ack and conf.budget_acknowledged_at is None:
        conf.budget_acknowledged_at = now
        changed = True
    if changed:
        db.commit()

    ack_ts = conf.high_value_acknowledged_at or conf.budget_acknowledged_at or now
    return {
        "confirmation_id": conf.confirmation_id,
        "total": conf.total,
        "requires_high_value_ack": conf.requires_high_value_ack,
        "high_value_acknowledged": bool(conf.high_value_acknowledged_at is not None),
        "requires_budget_ack": bool(conf.requires_budget_ack),
        "budget_acknowledged": bool(conf.budget_acknowledged_at is not None),
        "acknowledged_at": ensure_utc(ack_ts).isoformat(),
    }


def place_order(db: Session, user: User, confirmation_id: str) -> dict[str, Any]:
    if not confirmation_id or not confirmation_id.strip():
        raise PolicyError(
            code="INVALID_CONFIRMATION",
            message="A valid confirmation ID from preview_order is required.",
            http_status=400,
        )

    conf = _get_confirmation_for_update(db, confirmation_id)
    # Invariant 1 & 2: must exist and belong to authenticated user (do not leak others' IDs)
    if conf is None or conf.user_id != user.id:
        raise PolicyError(
            code="INVALID_CONFIRMATION",
            message="Confirmation ID is invalid or does not belong to you.",
            http_status=400,
        )
    # Invariant 3: unused (single-use)
    if conf.used_at is not None:
        raise PolicyError(
            code="CONFIRMATION_ALREADY_USED",
            message="This confirmation ID has already been used.",
            http_status=409,
        )
    # Invariant 4: unexpired
    now = utcnow()
    if ensure_utc(conf.expires_at) < now:
        raise PolicyError(
            code="CONFIRMATION_EXPIRED",
            message="This confirmation ID has expired. Please preview your order again.",
            http_status=409,
        )

    # Lock cart row on PostgreSQL to prevent concurrent double-placement
    cart_stmt = select(Cart).where(Cart.id == conf.cart_id)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        cart_stmt = cart_stmt.with_for_update()
    cart = db.scalars(cart_stmt).first()
    if cart is None or cart.user_id != user.id or cart.status != "ACTIVE":
        raise PolicyError(
            code="CART_MODIFIED_AFTER_PREVIEW",
            message="The cart associated with this confirmation is no longer active.",
            http_status=409,
        )

    # Invariants 5, 6, 7: same city, open restaurant, all dishes pass diet/allergens, unchanged snapshot
    restaurant, paired, live_total, eta_minutes, address_snapshot, live_hash = _validate_cart_snapshot(
        db, user, cart
    )
    if live_hash != conf.cart_snapshot_hash or live_total != conf.total:
        raise PolicyError(
            code="CART_MODIFIED_AFTER_PREVIEW",
            message="Your cart, prices, or delivery address changed after preview. Please preview again.",
            http_status=409,
        )

    # Invariant 8a: explicit acknowledgement required above high-value threshold
    if conf.requires_high_value_ack and conf.high_value_acknowledged_at is None:
        raise PolicyError(
            code="HIGH_VALUE_ACK_REQUIRED",
            message=(
                f"Order total (₹{live_total}) exceeds ₹{settings.high_value_order_threshold}. "
                "Explicit human confirmation is required via the Twiggy app or "
                "POST /api/orders/{confirmation_id}/acknowledge before placing the order."
            ),
            http_status=409,
            details={
                "confirmation_id": conf.confirmation_id,
                "total": live_total,
                "threshold": settings.high_value_order_threshold,
            },
        )

    # Invariant 8b: explicit acknowledgement required above default profile budget
    exceeds_profile_now = bool(user.default_budget is not None and live_total > user.default_budget)
    if (conf.requires_budget_ack or exceeds_profile_now) and conf.budget_acknowledged_at is None:
        raise PolicyError(
            code="BUDGET_ACK_REQUIRED",
            message=(
                f"Order total (₹{live_total}) exceeds your default profile budget of ₹{user.default_budget}. "
                "Explicit human confirmation is required via the Twiggy app or "
                "POST /api/orders/{confirmation_id}/acknowledge before placing the order."
            ),
            http_status=409,
            details={
                "confirmation_id": conf.confirmation_id,
                "total": live_total,
                "profile_budget": user.default_budget,
            },
        )

    order = Order(
        user_id=user.id,
        restaurant_id=restaurant.id,
        status="PLACED",
        total=live_total,
        eta_minutes=eta_minutes,
        address_snapshot=address_snapshot,
        placed_at=now,
        updated_at=now,
    )
    db.add(order)
    db.flush()

    for item, dish in paired:
        db.add(
            OrderItem(
                order_id=order.id,
                dish_id=dish.id,
                dish_name_snapshot=dish.name,
                quantity=item.quantity,
                price_snapshot=dish.price,
            )
        )

    db.add(
        OrderStatusEvent(
            order_id=order.id,
            old_status=None,
            new_status="PLACED",
            created_at=now,
        )
    )

    # Atomically consume confirmation and archive ordered cart
    conf.used_at = now
    cart.status = "ORDERED"
    cart.updated_at = now
    db.flush()
    db.add(Cart(user_id=user.id, status="ACTIVE", version=1))
    db.commit()
    db.refresh(order)

    return serialize_order(db, order)


def advance_order_status(
    db: Session, order: Order, now: datetime | None = None
) -> Order:
    """Lazily catch up persisted order status transitions based on elapsed time.

    Safe under concurrent callers on both SQLite and PostgreSQL via an atomic
    conditional UPDATE on orders.status plus UNIQUE(order_id, new_status) on
    order_status_events.
    """
    order_id = order.id
    old_status = order.status
    if old_status in ("DELIVERED", "CANCELLED"):
        return order

    interval = max(1, settings.order_status_interval_seconds)
    current_time = ensure_utc(now or utcnow())
    placed_at = ensure_utc(order.placed_at)
    elapsed_seconds = max(0.0, (current_time - placed_at).total_seconds())
    target_idx = min(len(ORDER_LIFECYCLE) - 1, int(elapsed_seconds // interval))
    current_idx = ORDER_LIFECYCLE.index(old_status)

    if target_idx <= current_idx:
        return order

    target_status = ORDER_LIFECYCLE[target_idx]
    try:
        claim = db.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == old_status)
            .values(status=target_status, updated_at=current_time)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            db.rollback()
            refreshed = db.get(Order, order_id)
            return refreshed if refreshed is not None else order

        prev = old_status
        for idx in range(current_idx + 1, target_idx + 1):
            nxt = ORDER_LIFECYCLE[idx]
            event_time = placed_at + timedelta(seconds=idx * interval)
            db.add(
                OrderStatusEvent(
                    order_id=order_id,
                    old_status=prev,
                    new_status=nxt,
                    created_at=event_time,
                )
            )
            prev = nxt

        db.commit()
    except IntegrityError:
        db.rollback()
        refreshed = db.get(Order, order_id)
        return refreshed if refreshed is not None else order

    db.refresh(order)
    return order


def serialize_order(db: Session, order: Order) -> dict[str, Any]:
    restaurant = db.get(Restaurant, order.restaurant_id)
    items = db.scalars(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id.asc())
    ).all()
    events = db.scalars(
        select(OrderStatusEvent)
        .where(OrderStatusEvent.order_id == order.id)
        .order_by(OrderStatusEvent.created_at.asc())
    ).all()
    return {
        "order_id": order.id,
        "status": order.status,
        "can_cancel": order.status in CANCELLABLE_STATUSES,
        "total": order.total,
        "eta_minutes": order.eta_minutes,
        "restaurant": {
            "id": order.restaurant_id,
            "name": restaurant.name if restaurant else order.restaurant_id,
            "city": restaurant.city if restaurant else "",
            "cuisine": restaurant.cuisine if restaurant else "",
        },
        "delivery_address": order.address_snapshot,
        "items": [
            {
                "dish_id": item.dish_id,
                "name": item.dish_name_snapshot,
                "quantity": item.quantity,
                "unit_price": item.price_snapshot,
                "line_total": item.price_snapshot * item.quantity,
            }
            for item in items
        ],
        "placed_at": ensure_utc(order.placed_at).isoformat(),
        "updated_at": ensure_utc(order.updated_at).isoformat(),
        "status_history": [
            {
                "old_status": ev.old_status,
                "new_status": ev.new_status,
                "timestamp": ensure_utc(ev.created_at).isoformat(),
            }
            for ev in events
        ],
    }


def _get_user_order(db: Session, user: User, order_id: str) -> Order:
    order = db.get(Order, order_id.strip())
    if order is None or order.user_id != user.id:
        raise PolicyError(
            code="ORDER_NOT_FOUND",
            message=f"Order '{order_id}' not found.",
            http_status=404,
            details={"order_id": order_id},
        )
    return order


def track_order(db: Session, user: User, order_id: str) -> dict[str, Any]:
    order = _get_user_order(db, user, order_id)
    order = advance_order_status(db, order)
    return serialize_order(db, order)


def list_orders(db: Session, user: User) -> list[dict[str, Any]]:
    orders = db.scalars(
        select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc())
    ).all()
    return [serialize_order(db, advance_order_status(db, order)) for order in orders]


def cancel_order(db: Session, user: User, order_id: str) -> dict[str, Any]:
    order = _get_user_order(db, user, order_id)
    order = advance_order_status(db, order)

    def _raise_for_status(status_val: str) -> None:
        if status_val == "CANCELLED":
            raise PolicyError(
                code="ORDER_ALREADY_CANCELLED",
                message=f"Order '{order_id}' is already cancelled.",
                http_status=409,
            )
        raise PolicyError(
            code="ORDER_NOT_CANCELLABLE",
            message=(
                f"Order '{order_id}' cannot be cancelled because it is already in "
                f"status '{status_val}'."
            ),
            http_status=409,
            details={"order_id": order_id, "status": status_val},
        )

    old_status = order.status
    if old_status not in CANCELLABLE_STATUSES:
        _raise_for_status(old_status)

    now = utcnow()
    oid = order.id
    try:
        claim = db.execute(
            update(Order)
            .where(Order.id == oid, Order.status == old_status)
            .values(status="CANCELLED", updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            db.rollback()
            refreshed = db.get(Order, oid)
            _raise_for_status(refreshed.status if refreshed is not None else old_status)

        db.add(
            OrderStatusEvent(
                order_id=oid,
                old_status=old_status,
                new_status="CANCELLED",
                created_at=now,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        refreshed = db.get(Order, oid)
        _raise_for_status(refreshed.status if refreshed is not None else "CANCELLED")

    db.refresh(order)
    return serialize_order(db, order)


def get_user_preferences(
    db: Session,
    user: User,
    *,
    restaurant_query: str | None = None,
    max_price: int | None = None,
    max_eta: int | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Derive preference memory strictly from the authenticated user's non-cancelled orders.

    Every remembered dish is revalidated against live diet, allergen, city, availability,
    and optional price/ETA constraints. Never invents preferences for first-time users.
    """
    orders = db.scalars(
        select(Order)
        .where(Order.user_id == user.id, Order.status != "CANCELLED")
        .order_by(Order.placed_at.desc())
    ).all()

    if not orders:
        return {
            "has_history": False,
            "completed_order_count": 0,
            "restaurant_filter": restaurant_query,
            "favorite_restaurants": [],
            "favorite_dishes": [],
            "favorite_cuisines": [],
            "avg_spice_level": None,
            "message": "No past non-cancelled orders found for your account.",
        }

    r_ids = list({o.restaurant_id for o in orders})
    restaurants = {
        r.id: r for r in db.scalars(select(Restaurant).where(Restaurant.id.in_(r_ids))).all()
    }

    needle = (restaurant_query or "").strip().lower()
    filtered_orders = []
    for o in orders:
        r = restaurants.get(o.restaurant_id)
        if needle:
            if r is None:
                continue
            if needle not in r.name.lower() and needle != r.id.lower():
                continue
        filtered_orders.append(o)

    if needle and not filtered_orders:
        return {
            "has_history": False,
            "completed_order_count": len(orders),
            "restaurant_filter": restaurant_query,
            "favorite_restaurants": [],
            "favorite_dishes": [],
            "favorite_cuisines": [],
            "avg_spice_level": None,
            "message": f"No past non-cancelled orders found matching restaurant '{restaurant_query}'.",
        }

    order_ids = [o.id for o in filtered_orders]
    order_items = db.scalars(select(OrderItem).where(OrderItem.order_id.in_(order_ids))).all()
    dish_ids = list({oi.dish_id for oi in order_items})
    dishes = {
        d.id: d for d in db.scalars(select(Dish).where(Dish.id.in_(dish_ids))).all()
    } if dish_ids else {}

    _, user_lat, user_lng = get_user_delivery_location(db, user)

    rest_counts: dict[str, int] = {}
    cuisine_counts: dict[str, int] = {}
    for o in filtered_orders:
        rest_counts[o.restaurant_id] = rest_counts.get(o.restaurant_id, 0) + 1
        r = restaurants.get(o.restaurant_id)
        if r is not None:
            cuisine_counts[r.cuisine] = cuisine_counts.get(r.cuisine, 0) + 1

    dish_stats: dict[str, dict[str, Any]] = {}
    spice_values: list[int] = []
    order_map = {o.id: o for o in filtered_orders}
    for oi in order_items:
        order_obj = order_map[oi.order_id]
        entry = dish_stats.setdefault(
            oi.dish_id,
            {
                "dish_id": oi.dish_id,
                "name": oi.dish_name_snapshot,
                "restaurant_id": order_obj.restaurant_id,
                "order_count": 0,
                "total_quantity": 0,
                "last_ordered_at": ensure_utc(order_obj.placed_at),
            },
        )
        entry["order_count"] += 1
        entry["total_quantity"] += oi.quantity
        placed = ensure_utc(order_obj.placed_at)
        if placed > entry["last_ordered_at"]:
            entry["last_ordered_at"] = placed

        dish_obj = dishes.get(oi.dish_id)
        if dish_obj is not None:
            spice_values.extend([dish_obj.spice_level] * oi.quantity)

    fav_restaurants = []
    for rid, cnt in sorted(rest_counts.items(), key=lambda kv: (-kv[1], kv[0]))[: max(1, limit)]:
        r = restaurants.get(rid)
        if r is None:
            continue
        fav_restaurants.append(
            {
                "restaurant_id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "order_count": cnt,
                "is_open": bool(r.is_open),
                "in_user_city": r.city.lower() == user.city.lower(),
                "accepting_orders": is_restaurant_accepting_orders(r)
                and r.city.lower() == user.city.lower(),
            }
        )

    fav_dishes = []
    for entry in sorted(
        dish_stats.values(),
        key=lambda e: (-e["order_count"], -e["total_quantity"], -e["last_ordered_at"].timestamp(), e["dish_id"]),
    )[: max(1, limit)]:
        dish = dishes.get(entry["dish_id"])
        rest = restaurants.get(entry["restaurant_id"])
        reasons: list[str] = []
        eta_min: int | None = None
        current_price: int | None = None
        if dish is None:
            reasons.append("Dish is no longer in the catalog.")
        if rest is None:
            reasons.append("Restaurant is no longer in the catalog.")
        else:
            if not is_restaurant_accepting_orders(rest):
                reasons.append(f"{rest.name} ({rest.id}) is currently closed.")
            if rest.city.lower() != user.city.lower():
                reasons.append(
                    f"{rest.name} ({rest.id}) is in {rest.city}, outside your delivery city ({user.city})."
                )
        if dish is not None:
            current_price = dish.price
            reasons.extend(get_dish_block_reasons(dish, user))
            if max_price is not None and dish.price > max_price:
                reasons.append(f"Current price ₹{dish.price} exceeds max ₹{max_price}.")
            if rest is not None:
                _, _, eta_min = calculate_eta(dish.prep_minutes, rest.lat, rest.lng, user_lat, user_lng)
                if max_eta is not None and eta_min > max_eta:
                    reasons.append(f"ETA {eta_min} min exceeds max {max_eta} min.")

        fav_dishes.append(
            {
                "dish_id": entry["dish_id"],
                "name": dish.name if dish is not None else entry["name"],
                "restaurant_id": entry["restaurant_id"],
                "restaurant_name": rest.name if rest is not None else entry["restaurant_id"],
                "order_count": entry["order_count"],
                "total_quantity": entry["total_quantity"],
                "last_ordered_at": entry["last_ordered_at"].isoformat(),
                "current_price": current_price,
                "eta_minutes": eta_min,
                "veg_type": dish.veg_type if dish is not None else None,
                "jain_friendly": bool(dish.jain_friendly) if dish is not None else None,
                "allergens": list(dish.allergens or []) if dish is not None else [],
                "is_currently_orderable": len(reasons) == 0,
                "unavailable_reasons": reasons,
            }
        )

    fav_cuisines = [
        {"cuisine": c, "order_count": cnt}
        for c, cnt in sorted(cuisine_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    avg_spice = round(sum(spice_values) / len(spice_values), 2) if spice_values else None

    return {
        "has_history": True,
        "completed_order_count": len(filtered_orders),
        "restaurant_filter": restaurant_query,
        "favorite_restaurants": fav_restaurants,
        "favorite_dishes": fav_dishes,
        "favorite_cuisines": fav_cuisines,
        "avg_spice_level": avg_spice,
        "message": (
            f"Derived from {len(filtered_orders)} past non-cancelled order(s). "
            "Always confirm with the user via preview_order before placing any order."
        ),
    }
