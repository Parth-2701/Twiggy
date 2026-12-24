from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database.connection import get_db
from app.database.models import User
from app.services import catalog_service

router = APIRouter(prefix="/api/restaurants", tags=["restaurants"])


@router.get("")
def list_restaurants(
    city: str | None = Query(default=None),
    cuisine: str | None = Query(default=None),
    query: str | None = Query(default=None),
    dish_query: str | None = Query(default=None),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_price_band: int | None = Query(default=None, ge=1, le=4),
    max_price: int | None = Query(default=None, gt=0),
    veg_only: bool = Query(default=False),
    jain_only: bool = Query(default=False),
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    max_eta: int | None = Query(default=None, gt=0),
    include_closed: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return catalog_service.search_restaurants(
        db,
        user,
        city=city,
        cuisine=cuisine,
        query=query,
        dish_query=dish_query,
        min_rating=min_rating,
        max_price_band=max_price_band,
        max_dish_price=max_price,
        veg_only=veg_only,
        jain_only=jain_only,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta=max_eta,
        include_closed=include_closed,
        enforce_user_city=True,
        limit=limit,
    )


@router.get("/{restaurant_id}/menu")
def restaurant_menu(
    restaurant_id: str,
    safe_only: bool = Query(default=True),
    veg_only: bool = Query(default=False),
    jain_only: bool = Query(default=False),
    max_price: int | None = Query(default=None, gt=0),
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    max_eta: int | None = Query(default=None, gt=0),
    dish_query: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return catalog_service.get_menu(
        db,
        user,
        restaurant_id,
        safe_only=safe_only,
        veg_only=veg_only,
        jain_only=jain_only,
        max_price=max_price,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta=max_eta,
        dish_query=dish_query,
    )
