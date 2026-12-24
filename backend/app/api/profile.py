from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, serialize_user_profile
from app.api.schemas import ProfilePatchRequest
from app.database.connection import get_db
from app.database.models import User, UserAddress
from app.services.policy_engine import normalize_allergens, normalize_city, normalize_diet
from data.seed import compute_city_centroids

router = APIRouter(prefix="/api/profile", tags=["profile"])


@router.get("")
def get_profile(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return serialize_user_profile(db, user)


@router.patch("")
def update_profile(
    payload: ProfilePatchRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    city_changed = False
    if payload.name is not None:
        user.name = payload.name.strip()
    if payload.diet is not None:
        user.diet = normalize_diet(payload.diet)
    if payload.allergens is not None:
        user.allergens = normalize_allergens(payload.allergens)
    if payload.city is not None:
        new_city = normalize_city(payload.city)
        if new_city != user.city:
            user.city = new_city
            city_changed = True
    if payload.clear_budget:
        user.default_budget = None
    elif payload.budget is not None:
        user.default_budget = payload.budget

    if payload.delivery_address is not None or city_changed:
        addr = db.scalars(
            select(UserAddress)
            .where(UserAddress.user_id == user.id)
            .order_by(UserAddress.is_default.desc(), UserAddress.created_at.asc())
            .limit(1)
        ).first()
        centroids = compute_city_centroids(db)
        c_lat, c_lng = centroids[user.city]

        if payload.delivery_address is not None:
            new_lat = (
                payload.delivery_address.latitude
                if payload.delivery_address.latitude is not None
                else c_lat
            )
            new_lng = (
                payload.delivery_address.longitude
                if payload.delivery_address.longitude is not None
                else c_lng
            )
            if addr is None:
                db.add(
                    UserAddress(
                        user_id=user.id,
                        label=payload.delivery_address.label.strip() or "Home",
                        address=payload.delivery_address.address.strip(),
                        latitude=new_lat,
                        longitude=new_lng,
                        is_default=True,
                    )
                )
            else:
                addr.label = payload.delivery_address.label.strip() or addr.label
                addr.address = payload.delivery_address.address.strip()
                addr.latitude = new_lat
                addr.longitude = new_lng
        elif city_changed:
            if addr is None:
                db.add(
                    UserAddress(
                        user_id=user.id,
                        label="Default",
                        address=f"{user.city} City Centre",
                        latitude=c_lat,
                        longitude=c_lng,
                        is_default=True,
                    )
                )
            else:
                addr.address = f"{user.city} City Centre"
                addr.latitude = c_lat
                addr.longitude = c_lng

    db.commit()
    db.refresh(user)
    return serialize_user_profile(db, user)
