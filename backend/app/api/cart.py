from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.schemas import CartAddRequest, CartUpdateRequest
from app.database.connection import get_db
from app.database.models import User
from app.services import cart_service

router = APIRouter(prefix="/api/cart", tags=["cart"])


@router.get("")
def get_cart(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cart_service.view_cart(db, user)


@router.post("/items")
def add_item(
    payload: CartAddRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cart_service.add_to_cart(
        db,
        user,
        dish_id=payload.dish_id,
        quantity=payload.quantity,
        jain_only=payload.jain_only,
    )


@router.patch("/items/{dish_id}")
def update_item(
    dish_id: str,
    payload: CartUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cart_service.update_cart_item(db, user, dish_id=dish_id, quantity=payload.quantity)


@router.delete("/items/{dish_id}")
def remove_item(
    dish_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cart_service.remove_from_cart(db, user, dish_id=dish_id)


@router.delete("")
def clear_active_cart(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cart_service.clear_cart(db, user)
