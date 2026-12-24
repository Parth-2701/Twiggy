from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.schemas import PlaceOrderRequest
from app.database.connection import get_db
from app.database.models import User
from app.services import order_service

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("/preview")
def preview_order(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.preview_order(db, user)


@router.post("/{confirmation_id}/acknowledge")
def acknowledge_high_value(
    confirmation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.acknowledge_high_value_order(db, user, confirmation_id)


@router.post("", status_code=status.HTTP_201_CREATED)
def place_order(
    payload: PlaceOrderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.place_order(db, user, payload.confirmation_id)


@router.get("")
def list_orders(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"orders": order_service.list_orders(db, user)}


@router.get("/{order_id}")
def get_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.track_order(db, user, order_id)


@router.post("/{order_id}/cancel")
def cancel_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.cancel_order(db, user, order_id)
