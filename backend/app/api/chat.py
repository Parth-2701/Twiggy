"""Chat endpoint with genuine incremental SSE streaming and correlated MCP tool traces.

SSE event schema emitted by POST /api/chat (when stream=true):
- conversation: {"conversation_id": str}
- tool_start:   {"call_id": str, "tool_name": str, "input": dict}
- tool_end:     {"call_id": str, "tool_name": str, "input": dict, "output": any, "latency_ms": int, "is_error": bool}
- token:        {"text": str}
- cart:         CartResponse dict
- done:         {"conversation_id", "reply", "tool_calls", "tool_call_count", "state", "model", "usage", "latency_ms"}
- error:        {"code": str, "message": str}
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.agent.graph import run_genie_turn
from app.api.deps import bearer_scheme, get_current_user
from app.config import settings
from app.database.connection import get_db
from app.database.models import AgentEvent, Conversation, User
from app.security import ensure_utc, utcnow
from app.services.ai_key_service import resolve_effective_gemini_key
from app.services.memory_service import VALID_MEMORY_SCOPES
from app.services.policy_engine import PolicyError

router = APIRouter(prefix="/api", tags=["chat"])


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    stream: bool = True


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _flatten_error_message(exc: BaseException, *, secret: str | None = None) -> str:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return _flatten_error_message(exc.exceptions[0], secret=secret)
    msg = str(exc)
    if secret and secret in msg:
        msg = msg.replace(secret, "[REDACTED]")
    return msg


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
    # Resolve personal BYOK key -> shared GEMINI_API_KEY -> fail safely (never mixes keys)
    effective_key, _key_source = resolve_effective_gemini_key(user)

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
                gemini_api_key=effective_key,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    async def event_stream():
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        active_call_ids: dict[str, list[str]] = {}
        streamed_any = False

        def on_conversation(conv_id: str) -> None:
            queue.put_nowait(("conversation", {"conversation_id": conv_id}))

        def on_tool_start(name: str, args: dict[str, Any]) -> None:
            call_id = f"tc_{uuid.uuid4().hex[:10]}"
            active_call_ids.setdefault(name, []).append(call_id)
            queue.put_nowait(("tool_start", {"call_id": call_id, "tool_name": name, "input": args}))

        def on_tool_end(record: dict[str, Any]) -> None:
            name = record.get("tool_name", "")
            stack = active_call_ids.get(name) or []
            call_id = stack.pop(0) if stack else f"tc_{uuid.uuid4().hex[:10]}"
            queue.put_nowait(("tool_end", {"call_id": call_id, **record}))

        def on_token(delta: str) -> None:
            nonlocal streamed_any
            if delta:
                streamed_any = True
                queue.put_nowait(("token", {"text": delta}))

        async def _worker():
            try:
                result = await run_genie_turn(
                    db,
                    user,
                    message=payload.message,
                    bearer_token=bearer_token,
                    conversation_id=payload.conversation_id,
                    mcp_url=mcp_url,
                    gemini_api_key=effective_key,
                    on_conversation=on_conversation,
                    on_token=on_token,
                    on_tool_start=on_tool_start,
                    on_tool_end=on_tool_end,
                )
                reply = result["reply"]
                # If the provider returned a reply without streaming deltas (e.g. non-streaming fallback),
                # emit the complete reply once so the client always displays it.
                if not streamed_any and reply:
                    queue.put_nowait(("token", {"text": reply}))
                queue.put_nowait(("cart", result["cart"]))
                queue.put_nowait(
                    (
                        "done",
                        {
                            "conversation_id": result["conversation_id"],
                            "title": result.get("title"),
                            "memory_scope": result.get("memory_scope"),
                            "effective_memory_scope": result.get("effective_memory_scope"),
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
            except asyncio.CancelledError:
                raise
            except PolicyError as exc:
                queue.put_nowait(("error", {"code": exc.code, "message": _flatten_error_message(exc, secret=effective_key)}))
            except PermissionError as exc:
                queue.put_nowait(("error", {"code": "FORBIDDEN", "message": _flatten_error_message(exc, secret=effective_key)}))
            except Exception as exc:
                queue.put_nowait(("error", {"code": "AGENT_ERROR", "message": _flatten_error_message(exc, secret=effective_key)}))
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(_worker())
        try:
            while True:
                if await request.is_disconnected():
                    break
                item = await queue.get()
                if item is None:
                    break
                ev_name, ev_data = item
                yield _sse_event(ev_name, ev_data)
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class CreateConversationRequest(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    memory_scope: str = Field(default="all_chats")


class UpdateConversationRequest(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    memory_scope: str | None = None


def _serialize_conversation_summary(conv: Conversation) -> dict[str, Any]:
    messages = (conv.state or {}).get("messages") or []
    last_preview = ""
    if messages:
        last_preview = str(messages[-1].get("content") or "").strip().replace("\n", " ")[:120]
    return {
        "conversation_id": conv.id,
        "title": conv.title or "New chat",
        "title_is_custom": bool(conv.title_is_custom),
        "memory_scope": conv.memory_scope if conv.memory_scope in VALID_MEMORY_SCOPES else "all_chats",
        "message_count": len(messages),
        "last_message_preview": last_preview,
        "created_at": ensure_utc(conv.created_at).isoformat(),
        "updated_at": ensure_utc(conv.updated_at).isoformat(),
    }


@router.get("/conversations")
def list_conversations(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc(), Conversation.created_at.desc())
    ).all()
    return {"conversations": [_serialize_conversation_summary(r) for r in rows]}


@router.post("/conversations", status_code=status.HTTP_201_CREATED)
def create_conversation(
    payload: CreateConversationRequest | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    req = payload or CreateConversationRequest()
    scope = (req.memory_scope or "all_chats").strip()
    if scope not in VALID_MEMORY_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="memory_scope must be 'all_chats' or 'thread_only'.",
        )
    custom_title = (req.title or "").strip()
    now = utcnow()
    conv = Conversation(
        user_id=user.id,
        title=custom_title[:80] if custom_title else "New chat",
        title_is_custom=bool(custom_title),
        memory_scope=scope,
        state={"messages": [], "meta": {"memory_scope": scope}},
        created_at=now,
        updated_at=now,
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return _serialize_conversation_summary(conv)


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
        "title": conv.title or "New chat",
        "title_is_custom": bool(conv.title_is_custom),
        "memory_scope": conv.memory_scope if conv.memory_scope in VALID_MEMORY_SCOPES else "all_chats",
        "created_at": ensure_utc(conv.created_at).isoformat(),
        "updated_at": ensure_utc(conv.updated_at).isoformat(),
        "messages": (conv.state or {}).get("messages", []),
        "meta": (conv.state or {}).get("meta", {}),
        "tool_events": [
            {
                "tool_name": ev.tool_name,
                "input": ev.input_payload,
                "output": ev.output_payload,
                "latency_ms": ev.latency_ms,
                "is_error": ev.is_error,
                "created_at": ensure_utc(ev.created_at).isoformat(),
            }
            for ev in events
        ],
    }


@router.patch("/conversations/{conversation_id}")
def update_conversation(
    conversation_id: str,
    payload: UpdateConversationRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id.strip())
    if conv is None or conv.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    if payload.title is not None:
        cleaned_title = payload.title.strip()
        if not cleaned_title:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Conversation title cannot be empty.",
            )
        conv.title = cleaned_title[:80]
        conv.title_is_custom = True
    if payload.memory_scope is not None:
        scope = payload.memory_scope.strip()
        if scope not in VALID_MEMORY_SCOPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="memory_scope must be 'all_chats' or 'thread_only'.",
            )
        conv.memory_scope = scope
        state_copy = dict(conv.state or {})
        meta_copy = dict(state_copy.get("meta") or {})
        meta_copy["memory_scope"] = scope
        state_copy["meta"] = meta_copy
        conv.state = state_copy
    conv.updated_at = utcnow()
    db.commit()
    db.refresh(conv)
    return _serialize_conversation_summary(conv)


@router.delete("/conversations/{conversation_id}")
def delete_conversation(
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
    # Delete associated tool events explicitly; UserMemory rows use ON DELETE SET NULL
    # and remain preserved along with profile, carts, orders, and other threads.
    db.execute(
        delete(AgentEvent).where(
            AgentEvent.conversation_id == conv.id,
            AgentEvent.user_id == user.id,
        )
    )
    db.delete(conv)
    db.commit()
    return {"deleted": True, "conversation_id": conv.id}
