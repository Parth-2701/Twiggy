from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import serialize_user_profile
from app.api.schemas import LoginRequest, SignupRequest
from app.database.connection import get_db
from app.database.models import Cart, User, UserAddress
from app.security import create_access_token, hash_password, verify_password
from app.services.policy_engine import normalize_allergens, normalize_city, normalize_diet
from data.seed import compute_city_centroids

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _resolve_coords(
    db: Session, city: str, lat: float | None, lng: float | None
) -> tuple[float, float]:
    if lat is not None and lng is not None:
        return lat, lng
    centroids = compute_city_centroids(db)
    if city in centroids:
        return centroids[city]
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"No coordinates available for city '{city}'.",
    )


@router.post("/signup", status_code=status.HTTP_201_CREATED)
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Please provide a valid email address.",
        )

    existing = db.scalars(select(User).where(User.email == email)).first()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    city = normalize_city(payload.city)
    diet = normalize_diet(payload.diet)
    allergens = normalize_allergens(payload.allergens)
    lat, lng = _resolve_coords(
        db, city, payload.delivery_address.latitude, payload.delivery_address.longitude
    )

    user = User(
        email=email,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
        diet=diet,
        allergens=allergens,
        city=city,
        default_budget=payload.budget,
        is_eval=False,
    )
    db.add(user)
    db.flush()

    db.add(
        UserAddress(
            user_id=user.id,
            label=payload.delivery_address.label.strip() or "Home",
            address=payload.delivery_address.address.strip(),
            latitude=lat,
            longitude=lng,
            is_default=True,
        )
    )
    db.add(Cart(user_id=user.id, status="ACTIVE", version=1))
    db.commit()
    db.refresh(user)

    token = create_access_token(user.id)
    return {
        "token": token,
        "token_type": "bearer",
        "user": serialize_user_profile(db, user),
    }


@router.post("/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    user = db.scalars(select(User).where(User.email == email)).first()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = create_access_token(user.id)
    return {
        "token": token,
        "token_type": "bearer",
        "user": serialize_user_profile(db, user),
    }
