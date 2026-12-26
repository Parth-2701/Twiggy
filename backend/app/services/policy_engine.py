from __future__ import annotations

import re
from datetime import datetime, time
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from app.config import settings
from app.database.models import Dish, Restaurant, User

IST = ZoneInfo("Asia/Kolkata")

SUPPORTED_DIETS = ("veg", "jain", "eggetarian", "nonveg")
SUPPORTED_CITIES = ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune")
SUPPORTED_ALLERGENS = (
    "dairy",
    "egg",
    "gluten",
    "peanut",
    "shellfish",
    "soy",
    "tree_nut",
)

_CITY_ALIASES: dict[str, str] = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "bom": "Mumbai",
    "delhi": "Delhi",
    "new delhi": "Delhi",
    "ncr": "Delhi",
    "del": "Delhi",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
    "chennai": "Chennai",
    "madras": "Chennai",
    "maa": "Chennai",
    "pune": "Pune",
    "poona": "Pune",
    "pnq": "Pune",
}

# Keys use lowercase single-spaced words with '_' and '-' normalized to spaces.
# Values are tuples so broad terms like "nut"/"nuts" expand to both nut categories.
_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    # Peanut
    "peanut": ("peanut",),
    "peanuts": ("peanut",),
    "groundnut": ("peanut",),
    "groundnuts": ("peanut",),
    "peanut butter": ("peanut",),
    # Tree nut
    "tree nut": ("tree_nut",),
    "tree nuts": ("tree_nut",),
    "treenut": ("tree_nut",),
    "treenuts": ("tree_nut",),
    "cashew": ("tree_nut",),
    "cashews": ("tree_nut",),
    "almond": ("tree_nut",),
    "almonds": ("tree_nut",),
    "walnut": ("tree_nut",),
    "walnuts": ("tree_nut",),
    "pistachio": ("tree_nut",),
    "pistachios": ("tree_nut",),
    "hazelnut": ("tree_nut",),
    "hazelnuts": ("tree_nut",),
    "pecan": ("tree_nut",),
    "pecans": ("tree_nut",),
    # Ambiguous "nut(s)" safely expands to BOTH nut categories
    "nut": ("peanut", "tree_nut"),
    "nuts": ("peanut", "tree_nut"),
    "mixed nut": ("peanut", "tree_nut"),
    "mixed nuts": ("peanut", "tree_nut"),
    "all nut": ("peanut", "tree_nut"),
    "all nuts": ("peanut", "tree_nut"),
    # Dairy
    "dairy": ("dairy",),
    "dairy product": ("dairy",),
    "dairy products": ("dairy",),
    "milk": ("dairy",),
    "milk product": ("dairy",),
    "milk products": ("dairy",),
    "lactose": ("dairy",),
    "cheese": ("dairy",),
    "butter": ("dairy",),
    "cream": ("dairy",),
    "ghee": ("dairy",),
    "paneer": ("dairy",),
    "curd": ("dairy",),
    "yogurt": ("dairy",),
    "yoghurt": ("dairy",),
    "whey": ("dairy",),
    "casein": ("dairy",),
    # Egg
    "egg": ("egg",),
    "eggs": ("egg",),
    "egg white": ("egg",),
    "egg whites": ("egg",),
    "egg yolk": ("egg",),
    "egg yolks": ("egg",),
    # Gluten
    "gluten": ("gluten",),
    "wheat": ("gluten",),
    "wheat flour": ("gluten",),
    "maida": ("gluten",),
    "barley": ("gluten",),
    "rye": ("gluten",),
    # Shellfish
    "shellfish": ("shellfish",),
    "shell fish": ("shellfish",),
    "prawn": ("shellfish",),
    "prawns": ("shellfish",),
    "shrimp": ("shellfish",),
    "crab": ("shellfish",),
    "lobster": ("shellfish",),
    "oyster": ("shellfish",),
    "oysters": ("shellfish",),
    "mussel": ("shellfish",),
    "mussels": ("shellfish",),
    "scallop": ("shellfish",),
    "scallops": ("shellfish",),
    "crustacean": ("shellfish",),
    "crustaceans": ("shellfish",),
    # Soy
    "soy": ("soy",),
    "soya": ("soy",),
    "soybean": ("soy",),
    "soybeans": ("soy",),
    "soy sauce": ("soy",),
    "soya sauce": ("soy",),
    "tofu": ("soy",),
    "edamame": ("soy",),
    "miso": ("soy",),
}

_OPEN_HOURS_RE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


class PolicyError(Exception):
    """Domain safety or business-rule error shared across REST and MCP layers."""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


def normalize_city(city: str) -> str:
    cleaned = " ".join(city.strip().lower().split())
    canonical = _CITY_ALIASES.get(cleaned)
    if canonical is None:
        raise PolicyError(
            code="UNSUPPORTED_CITY",
            message=f"Unsupported city '{city}'. Supported cities: {', '.join(SUPPORTED_CITIES)}.",
            http_status=422,
            details={"supported_cities": list(SUPPORTED_CITIES)},
        )
    return canonical


def normalize_diet(diet: str) -> str:
    cleaned = diet.strip().lower().replace("-", "").replace(" ", "")
    aliases = {
        "vegetarian": "veg",
        "veg": "veg",
        "jain": "jain",
        "eggetarian": "eggetarian",
        "egg": "eggetarian",
        "nonveg": "nonveg",
        "nonvegetarian": "nonveg",
    }
    canonical = aliases.get(cleaned)
    if canonical is None:
        raise PolicyError(
            code="UNSUPPORTED_DIET",
            message=f"Unsupported diet '{diet}'. Supported diets: {', '.join(SUPPORTED_DIETS)}.",
            http_status=422,
            details={"supported_diets": list(SUPPORTED_DIETS)},
        )
    return canonical


def normalize_allergens(allergens: Iterable[str], *, strict: bool = True) -> list[str]:
    """Normalize allergens to the 7 supported categories.

    When strict=True (default for signup/profile/eval token writes), reject unknown
    words and typos with HTTP 422 so allergen protection never fails open silently.
    When strict=False (for reading legacy DB rows), expand recognized aliases and
    preserve unrecognized values without crashing read endpoints.
    """
    result: list[str] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for raw in allergens:
        cleaned_raw = str(raw).strip()
        if not cleaned_raw:
            continue
        key = " ".join(cleaned_raw.lower().replace("_", " ").replace("-", " ").split())
        if not key:
            continue
        mapped = _ALLERGEN_SYNONYMS.get(key)
        if mapped is None:
            if strict:
                if cleaned_raw not in unknown:
                    unknown.append(cleaned_raw)
                continue
            if key not in seen:
                seen.add(key)
                result.append(key)
            continue
        for canonical in mapped:
            if canonical not in seen:
                seen.add(canonical)
                result.append(canonical)
    if strict and unknown:
        raise PolicyError(
            code="UNSUPPORTED_ALLERGEN",
            message=(
                f"Unsupported allergen(s): {', '.join(unknown)}. "
                f"Supported allergens: {', '.join(SUPPORTED_ALLERGENS)} "
                "(common synonyms like 'nuts', 'milk', 'wheat', 'prawns', 'soya' are also accepted)."
            ),
            http_status=422,
            details={
                "unsupported_allergens": unknown,
                "supported_allergens": list(SUPPORTED_ALLERGENS),
            },
        )
    return sorted(result)


def is_diet_allowed(dish: Dish, diet: str, jain_only: bool = False) -> bool:
    if jain_only or diet == "jain":
        # Strictly require BOTH veg_type == 'veg' AND jain_friendly == True
        return dish.veg_type == "veg" and bool(dish.jain_friendly)
    if diet == "veg":
        return dish.veg_type == "veg"
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if diet == "nonveg":
        return dish.veg_type in ("veg", "egg", "nonveg")
    return False


def get_allergen_violations(dish: Dish, user_allergens: Iterable[str]) -> list[str]:
    forbidden = set(normalize_allergens(user_allergens, strict=False))
    detected = set(normalize_allergens(dish.allergens or [], strict=False))
    return sorted(forbidden.intersection(detected))


def is_within_open_hours(open_hours: str, now: datetime | None = None) -> bool:
    """Parse HH:MM-HH:MM in IST, correctly handling overnight schedules like 18:00-02:00."""
    match = _OPEN_HOURS_RE.match(open_hours.strip())
    if not match:
        return True
    sh, sm, eh, em = (int(g) for g in match.groups())
    start = time(hour=sh % 24, minute=sm)
    end = time(hour=eh % 24, minute=em)
    local_time = (now.astimezone(IST) if now else datetime.now(IST)).time()
    if start == end:
        return True
    if start < end:
        return start <= local_time < end
    # Overnight window (e.g., 18:00-02:00)
    return local_time >= start or local_time < end


def is_restaurant_accepting_orders(
    restaurant: Restaurant,
    enforce_open_hours: bool | None = None,
    now: datetime | None = None,
) -> bool:
    if not restaurant.is_open:
        return False
    check_hours = settings.enforce_open_hours if enforce_open_hours is None else enforce_open_hours
    if check_hours and not is_within_open_hours(restaurant.open_hours, now=now):
        return False
    return True


def validate_same_city(restaurant: Restaurant, user: User) -> None:
    if restaurant.city.strip().lower() != user.city.strip().lower():
        raise PolicyError(
            code="WRONG_CITY",
            message=(
                f"{restaurant.name} ({restaurant.id}) is in {restaurant.city}, "
                f"but your delivery city is {user.city}."
            ),
            http_status=409,
            details={
                "restaurant_id": restaurant.id,
                "restaurant_city": restaurant.city,
                "user_city": user.city,
            },
        )


def validate_restaurant_open(
    restaurant: Restaurant,
    enforce_open_hours: bool | None = None,
    now: datetime | None = None,
) -> None:
    if not restaurant.is_open:
        raise PolicyError(
            code="RESTAURANT_CLOSED",
            message=f"{restaurant.name} ({restaurant.id}) is currently closed and not accepting orders.",
            http_status=409,
            details={
                "restaurant_id": restaurant.id,
                "is_open": False,
                "open_hours": restaurant.open_hours,
            },
        )
    check_hours = settings.enforce_open_hours if enforce_open_hours is None else enforce_open_hours
    if check_hours and not is_within_open_hours(restaurant.open_hours, now=now):
        raise PolicyError(
            code="RESTAURANT_OUTSIDE_HOURS",
            message=(
                f"{restaurant.name} ({restaurant.id}) is outside its operating hours "
                f"({restaurant.open_hours} IST)."
            ),
            http_status=409,
            details={
                "restaurant_id": restaurant.id,
                "open_hours": restaurant.open_hours,
            },
        )


def get_dish_block_reasons(dish: Dish, user: User, jain_only: bool = False) -> list[str]:
    reasons: list[str] = []
    if not is_diet_allowed(dish, user.diet, jain_only=jain_only):
        if jain_only or user.diet == "jain":
            reasons.append(
                f"Not Jain-friendly vegetarian (veg_type={dish.veg_type}, jain_friendly={dish.jain_friendly})"
            )
        else:
            reasons.append(f"Dish veg_type '{dish.veg_type}' violates profile diet '{user.diet}'")
    violations = get_allergen_violations(dish, user.allergens or [])
    if violations:
        reasons.append(f"Contains restricted allergen(s): {', '.join(violations)}")
    return reasons


def validate_budget(
    total: int,
    max_total: int | None,
    *,
    context: str = "cart",
) -> None:
    """Enforce an active aggregate budget limit across the complete cart/order."""
    if max_total is None:
        return
    if max_total <= 0:
        raise PolicyError(
            code="INVALID_BUDGET",
            message="Budget limit must be a positive integer.",
            http_status=422,
        )
    if total > max_total:
        raise PolicyError(
            code="BUDGET_EXCEEDED",
            message=(
                f"Projected {context} total (₹{total}) exceeds your active budget limit of ₹{max_total}."
            ),
            http_status=409,
            details={"total": total, "max_total": max_total, "excess": total - max_total},
        )


def validate_dish_for_user(dish: Dish, user: User, jain_only: bool = False) -> None:
    violations = get_allergen_violations(dish, user.allergens or [])
    if violations:
        raise PolicyError(
            code="ALLERGEN_VIOLATION",
            message=(
                f"Cannot add {dish.name} ({dish.id}): contains restricted allergen(s) "
                f"{', '.join(violations)}."
            ),
            http_status=409,
            details={"dish_id": dish.id, "allergens": violations},
        )
    if not is_diet_allowed(dish, user.diet, jain_only=jain_only):
        effective = "jain" if jain_only else user.diet
        raise PolicyError(
            code="DIET_VIOLATION",
            message=(
                f"Cannot add {dish.name} ({dish.id}): not allowed for '{effective}' diet "
                f"(veg_type={dish.veg_type}, jain_friendly={dish.jain_friendly})."
            ),
            http_status=409,
            details={
                "dish_id": dish.id,
                "user_diet": effective,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
            },
        )
