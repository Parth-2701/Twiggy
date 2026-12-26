from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database.connection import get_db
from app.database.models import User
from app.services import ai_key_service

router = APIRouter(prefix="/api/ai-settings", tags=["ai-settings"])


class SaveGeminiKeyRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)


@router.get("")
def get_ai_settings(
    user: User = Depends(get_current_user),
):
    return ai_key_service.get_ai_settings_status(user)


@router.put("/gemini-key")
async def save_gemini_key(
    payload: SaveGeminiKeyRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await ai_key_service.save_user_gemini_key(db, user, payload.api_key)


@router.delete("/gemini-key")
def delete_gemini_key(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return ai_key_service.delete_user_gemini_key(db, user)
