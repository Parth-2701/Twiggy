from __future__ import annotations

import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.schemas import EvalTokenRequest, EvalTokenResponse
from app.config import settings
from app.database.connection import get_db
from app.database.models import Cart, User, UserAddress
from app.security import create_access_token, hash_password
from app.services.policy_engine import normalize_allergens, normalize_city, normalize_diet
from data.seed import compute_city_centroids

router = APIRouter(prefix="/api/eval", tags=["evaluation"])


@router.post("/token", response_model=EvalTokenResponse)
def issue_eval_token(
    payload: EvalTokenRequest,
    db: Session = Depends(get_db),
) -> EvalTokenResponse:
    """Create a fresh evaluation user matching the supplied profile and return its bearer token."""
    if not settings.eval_token_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evaluation token endpoint is disabled.",
        )

    diet = normalize_diet(payload.diet)
    city = normalize_city(payload.city)
    allergens = normalize_allergens(payload.allergens)

    centroids = compute_city_centroids(db)
    if city not in centroids:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database is not seeded with restaurants for '{city}'.",
        )
    lat, lng = centroids[city]

    eval_uid = str(uuid.uuid4())
    user = User(
        id=eval_uid,
        email=f"eval-{eval_uid}@twiggy.local",
        name=f"Eval User ({city})",
        password_hash=hash_password(secrets.token_urlsafe(32)),
        diet=diet,
        allergens=allergens,
        city=city,
        default_budget=payload.budget,
        is_eval=True,
    )
    db.add(user)
    db.flush()

    db.add(
        UserAddress(
            user_id=user.id,
            label="Eval Default",
            address=f"{city} City Centre (Eval Default)",
            latitude=lat,
            longitude=lng,
            is_default=True,
        )
    )
    db.add(Cart(user_id=user.id, status="ACTIVE", version=1))
    db.commit()

    token = create_access_token(user.id, extra_claims={"is_eval": True})
    return EvalTokenResponse(token=token)
