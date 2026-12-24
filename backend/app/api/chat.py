from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.graph import run_genie_turn
from app.api.deps import bearer_scheme, get_current_user
from app.config import settings
from app.database.connection import get_db
from app.database.models import AgentEvent, Conversation, User

router = APIRouter(prefix="/api", tags=["chat"])


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    stream: bool = True


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _flatten_error_message(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return _flatten_error_message(exc.exceptions[0])
    return str(exc)


def _derive_mcp_url(request: Request) -> str:
    if settings.mcp_base_url:
        return settings.mcp_base_url
    return str(request.base_url).rstrip("/") + "/mcp"


@router.post("/chat")
async def chat_with_genie(
    payload: ChatRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not settings.gemini_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GEMINI_API_KEY is not configured. Add a free-tier Google AI Studio key to .env.",
        )

    bearer_token = credentials.credentials if credentials else ""
    mcp_url = _derive_mcp_url(request)

    if not payload.stream:
        try:
            return await run_genie_turn(
                db,
                user,
                message=payload.message,
                bearer_token=bearer_token,
                conversation_id=payload.conversation_id,
                mcp_url=mcp_url,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    async def event_stream():
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

        def on_tool_start(name: str, args: dict[str, Any]) -> None:
            queue.put_nowait(("tool_start", {"tool_name": name, "input": args}))

        def on_tool_end(record: dict[str, Any]) -> None:
            queue.put_nowait(("tool_end", record))

        async def _worker():
            try:
                result = await run_genie_turn(
                    db,
                    user,
                    message=payload.message,
                    bearer_token=bearer_token,
                    conversation_id=payload.conversation_id,
                    mcp_url=mcp_url,
                    on_tool_start=on_tool_start,
                    on_tool_end=on_tool_end,
                )
                queue.put_nowait(("conversation", {"conversation_id": result["conversation_id"]}))
                # Chunk reply into clean streamed deltas for smooth typing UX
                reply = result["reply"]
                chunk_size = 24
                for idx in range(0, len(reply), chunk_size):
                    queue.put_nowait(("token", {"text": reply[idx : idx + chunk_size]}))
                    await asyncio.sleep(0)
                queue.put_nowait(("cart", result["cart"]))
                queue.put_nowait(
                    (
                        "done",
                        {
                            "conversation_id": result["conversation_id"],
                            "reply": reply,
                            "tool_calls": result["tool_calls"],
                            "tool_call_count": result["tool_call_count"],
                            "state": result["state"],
                            "model": result["model"],
                            "usage": result["usage"],
                            "latency_ms": result["latency_ms"],
                        },
                    )
                )
            except PermissionError as exc:
                queue.put_nowait(("error", {"code": "FORBIDDEN", "message": str(exc)}))
            except Exception as exc:
                queue.put_nowait(("error", {"code": "AGENT_ERROR", "message": _flatten_error_message(exc)}))
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(_worker())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_name, ev_data = item
                yield _sse_event(ev_name, ev_data)
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/conversations/{conversation_id}")
def get_conversation(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id.strip())
    if conv is None or conv.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    events = db.scalars(
        select(AgentEvent)
        .where(AgentEvent.conversation_id == conv.id, AgentEvent.user_id == user.id)
        .order_by(AgentEvent.created_at.asc())
    ).all()
    return {
        "conversation_id": conv.id,
        "messages": (conv.state or {}).get("messages", []),
        "meta": (conv.state or {}).get("meta", {}),
        "tool_events": [
            {
                "tool_name": ev.tool_name,
                "input": ev.input_payload,
                "output": ev.output_payload,
                "latency_ms": ev.latency_ms,
                "is_error": ev.is_error,
                "created_at": ev.created_at.isoformat(),
            }
            for ev in events
        ],
    }
