from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import ai_settings, auth, cart, chat, evaluation, memories, orders, profile, restaurants
from app.config import settings
from app.database.connection import engine
from app.mcp.server import build_mcp_server, create_mcp_asgi_app
from app.services.policy_engine import PolicyError


def _parse_cors_origins() -> list[str]:
    origins = [o.strip().rstrip("/") for o in settings.cors_origins.split(",") if o.strip()]
    return origins or ["http://localhost:3000", "http://127.0.0.1:3000"]


def create_app() -> FastAPI:
    mcp_server = build_mcp_server()
    mcp_asgi_app = create_mcp_asgi_app(mcp_server)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp_server.session_manager.run():
            yield

    application = FastAPI(
        title="Twiggy Commerce API & MCP Server",
        version="0.4.0",
        description="Food-commerce backend, authenticated MCP server (/mcp), and Genie agent (/api/chat).",
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=_parse_cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.exception_handler(PolicyError)
    async def policy_error_handler(_request: Request, exc: PolicyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @application.get("/health", tags=["health"])
    def health_check():
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}

    application.include_router(auth.router)
    application.include_router(profile.router)
    application.include_router(ai_settings.router)
    application.include_router(memories.router)
    application.include_router(evaluation.router)
    application.include_router(restaurants.router)
    application.include_router(cart.router)
    application.include_router(orders.router)
    application.include_router(chat.router)

    # Mount authenticated Streamable HTTP MCP app directly at "/" so POST /mcp matches
    # with zero 307 redirect. FastAPI routes registered above take precedence.
    application.mount("/", mcp_asgi_app)
    return application


app = create_app()
