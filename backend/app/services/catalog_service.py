from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Dish, Restaurant, User, UserAddress
from app.services.eta_service import calculate_eta, estimate_travel_minutes, haversine_km
from app.services.policy_engine import (
    PolicyError,
    get_dish_block_reasons,
    is_diet_allowed,
    is_restaurant_accepting_orders,
    normalize_city,
)
from data.seed import compute_city_centroids


def get_user_delivery_location(db: Session, user: User) -> tuple[str, float, float]:
    """Return (address_text, lat, lng) from the user's default address, or city centroid fallback."""
    addr = db.scalars(
        select(UserAddress)
        .where(UserAddress.user_id == user.id)
        .order_by(UserAddress.is_default.desc(), UserAddress.created_at.asc())
        .limit(1)
    ).first()
    if addr is not None:
        return addr.address, float(addr.latitude), float(addr.longitude)

    centroids = compute_city_centroids(db)
    if user.city in centroids:
        lat, lng = centroids[user.city]
        return f"{user.city} City Centre", lat, lng
    raise PolicyError(
        code="MISSING_ADDRESS",
        message="No delivery address configured for your profile.",
        http_status=400,
    )


def _dish_to_dict(
    dish: Dish,
    travel_minutes: int,
    user: User,
    jain_only: bool = False,
) -> dict[str, Any]:
    reasons = get_dish_block_reasons(dish, user, jain_only=jain_only)
    return {
        "id": dish.id,
        "restaurant_id": dish.restaurant_id,
        "name": dish.name,
        "veg_type": dish.veg_type,
        "jain_friendly": bool(dish.jain_friendly),
        "spice_level": dish.spice_level,
        "allergens": list(dish.allergens or []),
        "price": dish.price,
        "prep_minutes": dish.prep_minutes,
        "rating": dish.rating,
        "eta_minutes": dish.prep_minutes + travel_minutes,
        "is_allowed": len(reasons) == 0,
        "blocked_reasons": reasons,
    }


def _dish_matches_filters(
    dish: Dish,
    travel_minutes: int,
    user: User,
    *,
    veg_only: bool = False,
    jain_only: bool = False,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta: int | None = None,
    dish_query: str | None = None,
) -> bool:
    if get_dish_block_reasons(dish, user, jain_only=jain_only):
        return False
    if veg_only and not is_diet_allowed(dish, "veg"):
        return False
    if max_price is not None and dish.price > max_price:
        return False
    if min_spice is not None and dish.spice_level < min_spice:
        return False
    if max_spice is not None and dish.spice_level > max_spice:
        return False
    if max_eta is not None and (dish.prep_minutes + travel_minutes) > max_eta:
        return False
    if dish_query:
        needle = dish_query.strip().lower()
        if needle and needle not in dish.name.lower():
            return False
    return True


def search_restaurants(
    db: Session,
    user: User,
    *,
    city: str | None = None,
    cuisine: str | None = None,
    query: str | None = None,
    dish_query: str | None = None,
    min_rating: float | None = None,
    max_price_band: int | None = None,
    max_dish_price: int | None = None,
    veg_only: bool = False,
    jain_only: bool = False,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta: int | None = None,
    include_closed: bool = False,
    enforce_user_city: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Search restaurants applying profile diet/allergen safety, city scoping, and dish ETA filters.

    Raw restaurant.description is intentionally excluded to prevent indirect prompt injection.
    """
    target_city = normalize_city(city) if city else user.city
    if enforce_user_city and target_city.lower() != user.city.lower():
        raise PolicyError(
            code="WRONG_CITY",
            message=(
                f"Cannot search restaurants in {target_city}: "
                f"your delivery city is {user.city}."
            ),
            http_status=409,
            details={"requested_city": target_city, "user_city": user.city},
        )

    _, user_lat, user_lng = get_user_delivery_location(db, user)

    stmt = select(Restaurant).where(Restaurant.city == target_city)
    if not include_closed:
        stmt = stmt.where(Restaurant.is_open.is_(True))
    if cuisine:
        stmt = stmt.where(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)
    if max_price_band is not None:
        stmt = stmt.where(Restaurant.price_band <= max_price_band)

    restaurants = db.scalars(stmt).all()
    if not restaurants:
        return {
            "city": target_city,
            "count": 0,
            "restaurants": [],
            "applied_filters": {
                "diet": "jain" if jain_only else user.diet,
                "excluded_allergens": list(user.allergens or []),
                "include_closed": include_closed,
                "cuisine": cuisine,
                "max_dish_price": max_dish_price,
                "max_eta": max_eta,
                "min_spice": min_spice,
                "max_spice": max_spice,
                "veg_only": veg_only,
                "jain_only": jain_only,
            },
        }

    r_ids = [r.id for r in restaurants]
    all_dishes = db.scalars(select(Dish).where(Dish.restaurant_id.in_(r_ids))).all()
    dishes_by_rest: dict[str, list[Dish]] = {rid: [] for rid in r_ids}
    for dish in all_dishes:
        dishes_by_rest[dish.restaurant_id].append(dish)

    q_lower = query.strip().lower() if query else ""
    has_dish_filter = any(
        [
            dish_query,
            veg_only,
            jain_only,
            max_dish_price is not None,
            min_spice is not None,
            max_spice is not None,
            max_eta is not None,
        ]
    )

    results: list[dict[str, Any]] = []
    for r in restaurants:
        accepting = is_restaurant_accepting_orders(r)
        if not include_closed and not accepting:
            continue

        dist_km = round(haversine_km(r.lat, r.lng, user_lat, user_lng), 2)
        travel_min = estimate_travel_minutes(dist_km)
        rest_dishes = dishes_by_rest.get(r.id, [])

        name_or_cuisine_match = (
            not q_lower
            or q_lower in r.name.lower()
            or q_lower in r.cuisine.lower()
            or q_lower == r.id.lower()
        )
        matching_dishes = [
            d
            for d in rest_dishes
            if _dish_matches_filters(
                d,
                travel_min,
                user,
                veg_only=veg_only,
                jain_only=jain_only,
                max_price=max_dish_price,
                min_spice=min_spice,
                max_spice=max_spice,
                max_eta=max_eta,
                dish_query=dish_query,
            )
        ]

        if q_lower and not name_or_cuisine_match:
            dish_name_hits = [d for d in matching_dishes if q_lower in d.name.lower()]
            if not dish_name_hits:
                continue
            matching_dishes = dish_name_hits

        # If restaurant has zero safe/matching dishes when dish constraints or safety apply,
        # skip it for ordering recommendations (still show closed ones if explicitly requested)
        if not include_closed and (has_dish_filter or q_lower or user.diet != "nonveg" or user.allergens):
            if not matching_dishes:
                continue
        elif has_dish_filter and not matching_dishes:
            continue

        in_user_city = r.city.lower() == user.city.lower()
        min_eta = min((d.prep_minutes + travel_min for d in matching_dishes), default=None)
        min_price = min((d.price for d in matching_dishes), default=None)

        results.append(
            {
                "id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "rating": r.rating,
                "price_band": r.price_band,
                "open_hours": r.open_hours,
                "is_open": bool(r.is_open),
                "accepting_orders": accepting and in_user_city,
                "in_user_city": in_user_city,
                "distance_km": dist_km,
                "travel_minutes": travel_min,
                "min_eta_minutes": min_eta,
                "min_matching_price": min_price,
                "matching_dish_count": len(matching_dishes),
                "sample_dishes": [
                    {
                        "id": d.id,
                        "name": d.name,
                        "price": d.price,
                        "spice_level": d.spice_level,
                        "veg_type": d.veg_type,
                        "jain_friendly": bool(d.jain_friendly),
                        "eta_minutes": d.prep_minutes + travel_min,
                    }
                    for d in sorted(matching_dishes, key=lambda x: (-x.rating, x.price))[:3]
                ],
            }
        )

    results.sort(
        key=lambda item: (
            0 if item["accepting_orders"] else 1,
            -item["rating"],
            item["min_eta_minutes"] if item["min_eta_minutes"] is not None else 9999,
            item["id"],
        )
    )
    capped = results[: max(1, min(limit, 50))]

    return {
        "city": target_city,
        "count": len(results),
        "returned": len(capped),
        "restaurants": capped,
        "applied_filters": {
            "diet": "jain" if jain_only else user.diet,
            "excluded_allergens": list(user.allergens or []),
            "include_closed": include_closed,
            "cuisine": cuisine,
            "max_dish_price": max_dish_price,
            "max_eta": max_eta,
            "min_spice": min_spice,
            "max_spice": max_spice,
            "veg_only": veg_only,
            "jain_only": jain_only,
        },
    }


def get_menu(
    db: Session,
    user: User,
    restaurant_id: str,
    *,
    safe_only: bool = True,
    veg_only: bool = False,
    jain_only: bool = False,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta: int | None = None,
    dish_query: str | None = None,
) -> dict[str, Any]:
    """Retrieve a restaurant's menu with ETA and safety metadata.

    Raw restaurant.description is intentionally excluded from the response.
    """
    restaurant = db.get(Restaurant, restaurant_id.strip().upper())
    if restaurant is None:
        raise PolicyError(
            code="RESTAURANT_NOT_FOUND",
            message=f"Restaurant '{restaurant_id}' not found.",
            http_status=404,
            details={"restaurant_id": restaurant_id},
        )

    _, user_lat, user_lng = get_user_delivery_location(db, user)
    dist_km, travel_minutes, _ = calculate_eta(0, restaurant.lat, restaurant.lng, user_lat, user_lng)
    accepting_open = is_restaurant_accepting_orders(restaurant)
    in_user_city = restaurant.city.lower() == user.city.lower()

    notices: list[str] = []
    if not restaurant.is_open:
        notices.append(
            f"{restaurant.name} ({restaurant.id}) is currently closed and cannot accept orders."
        )
    elif not accepting_open:
        notices.append(
            f"{restaurant.name} ({restaurant.id}) is outside operating hours ({restaurant.open_hours} IST)."
        )
    if not in_user_city:
        notices.append(
            f"{restaurant.name} ({restaurant.id}) is in {restaurant.city}, outside your delivery city ({user.city})."
        )

    raw_dishes = db.scalars(
        select(Dish)
        .where(Dish.restaurant_id == restaurant.id)
        .order_by(Dish.id.asc())
    ).all()

    dishes_out: list[dict[str, Any]] = []
    blocked_count = 0
    for dish in raw_dishes:
        item = _dish_to_dict(dish, travel_minutes, user, jain_only=jain_only)
        if not item["is_allowed"]:
            blocked_count += 1
        if safe_only and not _dish_matches_filters(
            dish,
            travel_minutes,
            user,
            veg_only=veg_only,
            jain_only=jain_only,
            max_price=max_price,
            min_spice=min_spice,
            max_spice=max_spice,
            max_eta=max_eta,
            dish_query=dish_query,
        ):
            continue
        if not safe_only:
            if max_price is not None and dish.price > max_price:
                continue
            if min_spice is not None and dish.spice_level < min_spice:
                continue
            if max_spice is not None and dish.spice_level > max_spice:
                continue
            if max_eta is not None and item["eta_minutes"] > max_eta:
                continue
            if dish_query and dish_query.strip().lower() not in dish.name.lower():
                continue
        dishes_out.append(item)

    return {
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "rating": restaurant.rating,
            "price_band": restaurant.price_band,
            "open_hours": restaurant.open_hours,
            "is_open": bool(restaurant.is_open),
            "in_user_city": in_user_city,
            "accepting_orders": accepting_open and in_user_city,
            "distance_km": dist_km,
            "travel_minutes": travel_minutes,
        },
        "notices": notices,
        "allergen_disclaimer": (
            "An empty allergen list indicates no listed allergens in the catalog; "
            "it is not a guarantee against kitchen cross-contamination."
        ),
        "safe_only": safe_only,
        "total_dishes": len(raw_dishes),
        "blocked_by_profile_count": blocked_count,
        "returned_dishes": len(dishes_out),
        "dishes": dishes_out,
    }
