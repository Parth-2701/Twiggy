from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database.connection import get_db
from app.database.models import User
from app.services import memory_service

router = APIRouter(prefix="/api/memories", tags=["memories"])


@router.get("")
def list_memories(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"memories": memory_service.list_user_memories(db, user)}


@router.delete("/{memory_id}")
def delete_memory(
    memory_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    memory_service.delete_user_memory(db, user, memory_id)
    return {"deleted": True}


@router.delete("")
def clear_memories(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    count = memory_service.clear_user_memories(db, user)
    return {"deleted_count": count}
