from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.deps import resolve_user_from_token
from app.database.connection import SessionLocal
from app.database.models import User

current_user_id_var: ContextVar[str | None] = ContextVar("twiggy_mcp_user_id", default=None)


def get_authenticated_user(db: Session) -> User:
    user_id = current_user_id_var.get()
    if not user_id:
        raise ToolError(
            json.dumps(
                {
                    "code": "UNAUTHORIZED",
                    "message": "Authentication required. Provide a valid Bearer token.",
                }
            )
        )
    user = db.get(User, user_id)
    if user is None:
        raise ToolError(
            json.dumps(
                {
                    "code": "UNAUTHORIZED",
                    "message": "Authenticated user no longer exists.",
                }
            )
        )
    return user


async def _send_json_error(send: Send, status_code: int, message: str) -> None:
    body = json.dumps({"error": {"code": "UNAUTHORIZED", "message": message}}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"www-authenticate", b"Bearer"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class MCPBearerAuthMiddleware:
    """ASGI middleware enforcing per-user Bearer authentication on /mcp."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not (path == "/mcp" or path.startswith("/mcp/")):
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth_header = headers.get(b"authorization", b"").decode("latin-1").strip()
        if not auth_header.lower().startswith("bearer "):
            await _send_json_error(send, 401, "Missing Bearer authorization token.")
            return

        token = auth_header[7:].strip()
        if not token:
            await _send_json_error(send, 401, "Empty Bearer authorization token.")
            return

        with SessionLocal() as db:
            user = resolve_user_from_token(db, token)
            if user is None:
                await _send_json_error(send, 401, "Invalid or expired Bearer token.")
                return
            user_id = user.id

        ctx_token = current_user_id_var.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            current_user_id_var.reset(ctx_token)
