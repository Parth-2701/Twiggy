from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.schemas import PlaceOrderRequest
from app.database.connection import get_db
from app.database.models import OrderStatusEvent, User
from app.security import ensure_utc
from app.services import order_service

STATUS_MESSAGES: dict[str, str] = {
    "PLACED": "Your order has been placed.",
    "ACCEPTED": "Restaurant accepted your order.",
    "PREPARING": "Your food is being prepared.",
    "OUT_FOR_DELIVERY": "Your order is out for delivery.",
    "DELIVERED": "Your order has been delivered.",
    "CANCELLED": "Your order was cancelled.",
}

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


@router.get("/preferences")
def get_preferences(
    restaurant_query: str | None = Query(default=None),
    max_price: int | None = Query(default=None, gt=0),
    max_eta: int | None = Query(default=None, gt=0),
    limit: int = Query(default=5, ge=1, le=20),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return order_service.get_user_preferences(
        db,
        user,
        restaurant_query=restaurant_query,
        max_price=max_price,
        max_eta=max_eta,
        limit=limit,
    )


@router.get("/{order_id}/stream")
async def stream_order_status(
    order_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    poll_seconds: float = Query(default=1.0, ge=0.1, le=10.0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Push persisted order-simulator status events to the authenticated owner via SSE."""
    # Authorize up front so invalid/cross-user requests fail immediately with HTTP 404.
    order_service.track_order(db, user, order_id)

    async def event_stream():
        seen_ids: set[str] = set()
        skip_until_found = bool(last_event_id and last_event_id.strip())
        resume_id = last_event_id.strip() if skip_until_found else None

        try:
            while True:
                if await request.is_disconnected():
                    break

                db.expire_all()
                order = order_service._get_user_order(db, user, order_id)
                order = order_service.advance_order_status(db, order)
                events = db.scalars(
                    select(OrderStatusEvent)
                    .where(OrderStatusEvent.order_id == order.id)
                    .order_by(OrderStatusEvent.created_at.asc(), OrderStatusEvent.id.asc())
                ).all()

                for ev in events:
                    if skip_until_found:
                        seen_ids.add(ev.id)
                        if ev.id == resume_id:
                            skip_until_found = False
                        continue
                    if ev.id in seen_ids:
                        continue
                    seen_ids.add(ev.id)
                    payload = {
                        "event_id": ev.id,
                        "order_id": order.id,
                        "old_status": ev.old_status,
                        "new_status": ev.new_status,
                        "message": STATUS_MESSAGES.get(
                            ev.new_status, f"Order status updated to {ev.new_status}."
                        ),
                        "timestamp": ensure_utc(ev.created_at).isoformat(),
                        "is_terminal": ev.new_status in ("DELIVERED", "CANCELLED"),
                    }
                    yield (
                        f"id: {ev.id}\n"
                        f"event: order_status\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    )

                if order.status in ("DELIVERED", "CANCELLED"):
                    break

                await asyncio.sleep(poll_seconds)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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
