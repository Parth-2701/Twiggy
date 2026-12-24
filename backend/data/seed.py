from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database.connection import SessionLocal
from app.database.models import Dish, Restaurant

VALID_VEG_TYPES = {"veg", "egg", "nonveg"}
REQUIRED_RESTAURANT_FIELDS = {
    "id",
    "name",
    "city",
    "cuisine",
    "description",
    "lat",
    "lng",
    "rating",
    "open_hours",
    "is_open",
    "price_band",
}
REQUIRED_DISH_FIELDS = {
    "id",
    "restaurant_id",
    "name",
    "veg_type",
    "jain_friendly",
    "spice_level",
    "allergens",
    "price",
    "prep_minutes",
    "rating",
}


@dataclass(frozen=True)
class SeedSummary:
    restaurants_upserted: int
    dishes_upserted: int
    total_restaurants: int
    total_dishes: int
    open_restaurants: int
    closed_restaurants: int
    cities: dict[str, int]
    jain_friendly_dishes: int
    spice_zero_dishes: int
    empty_allergen_dishes: int


def _validate_dataset(
    restaurants: list[dict[str, Any]], dishes: list[dict[str, Any]]
) -> None:
    if not restaurants:
        raise ValueError("restaurants.json is empty")
    if not dishes:
        raise ValueError("dishes.json is empty")

    restaurant_ids: set[str] = set()
    for idx, r in enumerate(restaurants):
        missing = REQUIRED_RESTAURANT_FIELDS - r.keys()
        if missing:
            raise ValueError(f"Restaurant index {idx} missing fields: {sorted(missing)}")
        rid = str(r["id"])
        if rid in restaurant_ids:
            raise ValueError(f"Duplicate restaurant id: {rid}")
        if not isinstance(r["is_open"], bool):
            raise ValueError(f"Restaurant {rid} is_open must be boolean")
        if not (0 <= float(r["rating"]) <= 5):
            raise ValueError(f"Restaurant {rid} rating out of range: {r['rating']}")
        if not (1 <= int(r["price_band"]) <= 4):
            raise ValueError(f"Restaurant {rid} price_band out of range: {r['price_band']}")
        restaurant_ids.add(rid)

    dish_ids: set[str] = set()
    for idx, d in enumerate(dishes):
        missing = REQUIRED_DISH_FIELDS - d.keys()
        if missing:
            raise ValueError(f"Dish index {idx} missing fields: {sorted(missing)}")
        did = str(d["id"])
        if did in dish_ids:
            raise ValueError(f"Duplicate dish id: {did}")
        if str(d["restaurant_id"]) not in restaurant_ids:
            raise ValueError(
                f"Dish {did} references unknown restaurant_id: {d['restaurant_id']}"
            )
        if d["veg_type"] not in VALID_VEG_TYPES:
            raise ValueError(f"Dish {did} has invalid veg_type: {d['veg_type']}")
        if not isinstance(d["jain_friendly"], bool):
            raise ValueError(f"Dish {did} jain_friendly must be boolean")
        # Preserve spice_level=0 (430 dishes in v1 dataset)
        if not (0 <= int(d["spice_level"]) <= 5):
            raise ValueError(f"Dish {did} spice_level out of range: {d['spice_level']}")
        if not isinstance(d["allergens"], list) or not all(
            isinstance(a, str) for a in d["allergens"]
        ):
            raise ValueError(f"Dish {did} allergens must be a list of strings")
        if int(d["price"]) < 0:
            raise ValueError(f"Dish {did} price must be >= 0: {d['price']}")
        if int(d["prep_minutes"]) < 0:
            raise ValueError(f"Dish {did} prep_minutes must be >= 0: {d['prep_minutes']}")
        if not (0 <= float(d["rating"]) <= 5):
            raise ValueError(f"Dish {did} rating out of range: {d['rating']}")
        dish_ids.add(did)


def seed_database(session: Session, dataset_dir: Path | None = None) -> SeedSummary:
    """Idempotently load restaurants and dishes, preserving all original IDs."""
    data_path = dataset_dir or settings.dataset_dir
    restaurants_path = data_path / "restaurants.json"
    dishes_path = data_path / "dishes.json"

    with restaurants_path.open("r", encoding="utf-8") as f:
        raw_restaurants: list[dict[str, Any]] = json.load(f)
    with dishes_path.open("r", encoding="utf-8") as f:
        raw_dishes: list[dict[str, Any]] = json.load(f)

    _validate_dataset(raw_restaurants, raw_dishes)

    for r in raw_restaurants:
        session.merge(
            Restaurant(
                id=str(r["id"]),
                name=str(r["name"]),
                city=str(r["city"]),
                cuisine=str(r["cuisine"]),
                # Keep raw description verbatim in DB (excluded from LLM context in MCP layer)
                description=str(r["description"]),
                lat=float(r["lat"]),
                lng=float(r["lng"]),
                rating=float(r["rating"]),
                open_hours=str(r["open_hours"]),
                is_open=bool(r["is_open"]),
                price_band=int(r["price_band"]),
            )
        )
    session.flush()

    for d in raw_dishes:
        session.merge(
            Dish(
                id=str(d["id"]),
                restaurant_id=str(d["restaurant_id"]),
                name=str(d["name"]),
                veg_type=str(d["veg_type"]),
                jain_friendly=bool(d["jain_friendly"]),
                spice_level=int(d["spice_level"]),
                allergens=[a.strip().lower() for a in d["allergens"]],
                price=int(d["price"]),
                prep_minutes=int(d["prep_minutes"]),
                rating=float(d["rating"]),
            )
        )
    session.commit()

    all_restaurants = session.scalars(select(Restaurant)).all()
    all_dishes = session.scalars(select(Dish)).all()

    city_counts = dict(sorted(Counter(r.city for r in all_restaurants).items()))
    open_count = sum(1 for r in all_restaurants if r.is_open)

    return SeedSummary(
        restaurants_upserted=len(raw_restaurants),
        dishes_upserted=len(raw_dishes),
        total_restaurants=len(all_restaurants),
        total_dishes=len(all_dishes),
        open_restaurants=open_count,
        closed_restaurants=len(all_restaurants) - open_count,
        cities=city_counts,
        jain_friendly_dishes=sum(1 for d in all_dishes if d.jain_friendly),
        spice_zero_dishes=sum(1 for d in all_dishes if d.spice_level == 0),
        empty_allergen_dishes=sum(1 for d in all_dishes if not d.allergens),
    )


def compute_city_centroids(session: Session) -> dict[str, tuple[float, float]]:
    """Deterministic city-centre coordinates derived from seeded restaurant locations."""
    rows = session.execute(select(Restaurant.city, Restaurant.lat, Restaurant.lng)).all()
    grouped: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for city, lat, lng in rows:
        grouped[city].append((lat, lng))
    return {
        city: (
            round(sum(p[0] for p in coords) / len(coords), 6),
            round(sum(p[1] for p in coords) / len(coords), 6),
        )
        for city, coords in sorted(grouped.items())
    }


def main() -> None:
    with SessionLocal() as session:
        summary = seed_database(session)
        centroids = compute_city_centroids(session)
        total_dishes_per_rest = session.execute(
            select(func.count(Dish.id)).group_by(Dish.restaurant_id)
        ).scalars().all()

    print("Seed completed successfully:")
    print(f"  Restaurants: {summary.total_restaurants} (open={summary.open_restaurants}, closed={summary.closed_restaurants})")
    print(f"  Cities: {summary.cities}")
    print(f"  Dishes: {summary.total_dishes} (per restaurant min={min(total_dishes_per_rest)}, max={max(total_dishes_per_rest)})")
    print(f"  Jain-friendly dishes: {summary.jain_friendly_dishes}")
    print(f"  spice_level=0 dishes preserved: {summary.spice_zero_dishes}")
    print(f"  Empty-allergen dishes: {summary.empty_allergen_dishes}")
    print(f"  City centroids: {centroids}")


if __name__ == "__main__":
    main()
