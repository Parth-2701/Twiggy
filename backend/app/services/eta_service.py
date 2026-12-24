from __future__ import annotations

import math

from app.config import settings

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two lat/lng points in kilometres."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, a)))


def estimate_travel_minutes(
    distance_km: float,
    road_factor: float | None = None,
    avg_speed_kmph: float | None = None,
) -> int:
    if distance_km <= 0:
        return 0
    factor = settings.road_distance_factor if road_factor is None else road_factor
    speed = settings.avg_delivery_speed_kmph if avg_speed_kmph is None else avg_speed_kmph
    road_km = distance_km * factor
    return math.ceil((road_km / speed) * 60.0)


def calculate_eta(
    prep_minutes: int,
    restaurant_lat: float,
    restaurant_lng: float,
    user_lat: float,
    user_lng: float,
) -> tuple[float, int, int]:
    """Return (distance_km, travel_minutes, total_eta_minutes)."""
    distance_km = haversine_km(restaurant_lat, restaurant_lng, user_lat, user_lng)
    travel_minutes = estimate_travel_minutes(distance_km)
    return round(distance_km, 2), travel_minutes, prep_minutes + travel_minutes
