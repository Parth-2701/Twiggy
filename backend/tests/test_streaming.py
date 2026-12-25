from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from typing import Any

import httpx2
import pytest
import uvicorn
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from sqlalchemy.orm import sessionmaker

import app.api.chat as chat_mod
import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.graph import sanitize_trace_payload
from app.database.connection import Base, build_engine, get_db
from app.main import create_app
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _StreamingScriptedLLM:
    """Emits genuine incremental AIMessageChunk deltas with a real pause between chunks."""

    def __init__(self, turns: list[list[AIMessageChunk]], delay_between_chunks: float = 0.0) -> None:
        self._turns = list(turns)
        self._delay = delay_between_chunks
        self.chunk_emitted_at: list[tuple[str, float]] = []

    def bind_tools(self, _tools: list[Any]):
        return self

    async def astream(self, _messages: list[BaseMessage]):
        assert self._turns, "No more scripted stream turns"
        chunks = self._turns.pop(0)
        for idx, chunk in enumerate(chunks):
            if self._delay > 0 and idx > 0 and not chunk.tool_call_chunks and not chunk.tool_calls:
                await asyncio.sleep(self._delay)
            if chunk.content and not chunk.tool_call_chunks and not chunk.tool_calls:
                self.chunk_emitted_at.append((str(chunk.content), time.monotonic()))
            yield chunk


class _FailingThenFallbackLLM:
    def __init__(self, should_fail: bool = True) -> None:
        self._should_fail = should_fail

    def bind_tools(self, _tools: list[Any]):
        return self

    async def astream(self, _messages: list[BaseMessage]):
        if self._should_fail:
            raise RuntimeError("404 NOT_FOUND: model unavailable")
        yield AIMessageChunk(content="Fallback reply ok")


@pytest.fixture(scope="module")
def stream_server(tmp_path_factory: pytest.TempPathFactory):
    db_file = tmp_path_factory.mktemp("phase5_stream") / "stream.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as s:
        seed_database(s)

    orig_auth = mcp_auth_mod.SessionLocal
    orig_srv = mcp_server_mod.SessionLocal
    test_app = create_app()

    def _override():
        with sf() as s:
            yield s

    test_app.dependency_overrides[get_db] = _override
    mcp_auth_mod.SessionLocal = sf
    mcp_server_mod.SessionLocal = sf

    port = _find_free_port()
    server = uvicorn.Server(uvicorn.Config(test_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx2.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    yield base_url, sf

    server.should_exit = True
    thread.join(timeout=5.0)
    test_app.dependency_overrides.clear()
    mcp_auth_mod.SessionLocal = orig_auth
    mcp_server_mod.SessionLocal = orig_srv
    eng.dispose()


def test_trace_payload_sanitization_redacts_secrets():
    raw = {
        "dish_id": "D0001",
        "authorization": "Bearer secret-jwt",
        "nested": {"api_key": "AIza-fake", "token": "abc", "safe": 42},
        "items": [{"password": "pw", "name": "Dosa"}],
    }
    clean = sanitize_trace_payload(raw)
    assert clean["dish_id"] == "D0001"
    assert clean["authorization"] == "[REDACTED]"
    assert clean["nested"]["api_key"] == "[REDACTED]"
    assert clean["nested"]["token"] == "[REDACTED]"
    assert clean["nested"]["safe"] == 42
    assert clean["items"][0]["password"] == "[REDACTED]"
    assert clean["items"][0]["name"] == "Dosa"


@pytest.mark.anyio
async def test_incremental_token_streaming_and_tool_call_correlation(stream_server, monkeypatch):
    base_url, _ = stream_server
    tok = httpx2.post(
        f"{base_url}/api/eval/token",
        json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        timeout=5.0,
    ).json()["token"]

    # Turn 1 calls TWO tools -> Turn 2 streams "Hello ", pauses 0.35s, then streams "world!"
    scripted = _StreamingScriptedLLM(
        turns=[
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "view_cart", "args": {}, "id": "c1"},
                        {"name": "search_restaurants", "args": {"max_dish_price": 300}, "id": "c2"},
                    ],
                )
            ],
            [
                AIMessageChunk(content="Hello "),
                AIMessageChunk(content="world!"),
            ],
        ],
        delay_between_chunks=0.35,
    )

    orig_run = chat_mod.run_genie_turn

    async def _wrapped_turn(db, user, **kwargs):
        kwargs["mcp_url"] = f"{base_url}/mcp"
        kwargs["llm"] = scripted
        return await orig_run(db, user, **kwargs)

    monkeypatch.setattr(chat_mod.settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(chat_mod, "run_genie_turn", _wrapped_turn)

    seen_events: list[tuple[str, dict[str, Any]]] = []
    token_received_at: list[tuple[str, float]] = []

    async with httpx2.AsyncClient(timeout=20.0) as client:
        async with client.stream(
            "POST",
            f"{base_url}/api/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"message": "find spicy veg", "stream": True},
        ) as resp:
            assert resp.status_code == 200
            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                while "\n\n" in buf:
                    block, buf = buf.split("\n\n", 1)
                    if not block.strip():
                        continue
                    ev = "message"
                    data_line = ""
                    for line in block.split("\n"):
                        if line.startswith("event:"):
                            ev = line[6:].strip()
                        elif line.startswith("data:"):
                            data_line += line[5:].strip()
                    if not data_line:
                        continue
                    data = json.loads(data_line)
                    seen_events.append((ev, data))
                    if ev == "token":
                        token_received_at.append((data["text"], time.monotonic()))

    assert [d["text"] for e, d in seen_events if e == "token"] == ["Hello ", "world!"], f"seen={seen_events}"
    assert len(scripted.chunk_emitted_at) == 2
    assert len(token_received_at) == 2
    # Proves first token delta arrived on the wire BEFORE chunk 2 was emitted by the model!
    first_recv_ts = token_received_at[0][1]
    second_emit_ts = scripted.chunk_emitted_at[1][1]
    assert first_recv_ts < second_emit_ts, (
        f"Expected incremental streaming (first_recv={first_recv_ts:.4f} < second_emit={second_emit_ts:.4f})"
    )
    starts = {d["call_id"]: d["tool_name"] for e, d in seen_events if e == "tool_start"}
    ends = {d["call_id"]: d["tool_name"] for e, d in seen_events if e == "tool_end"}
    assert len(starts) == 2
    assert starts == ends
    assert seen_events[0][0] == "conversation"
    assert seen_events[-1][0] == "done"
    assert seen_events[-1][1]["reply"] == "Hello world!"


@pytest.mark.anyio
async def test_streaming_error_event_emitted(stream_server, monkeypatch):
    base_url, _ = stream_server
    tok = httpx2.post(
        f"{base_url}/api/eval/token",
        json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
        timeout=5.0,
    ).json()["token"]

    async def _boom(db, user, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(chat_mod.settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(chat_mod, "run_genie_turn", _boom)

    async with httpx2.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{base_url}/api/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"message": "hi", "stream": True},
        )
    assert r.status_code == 200
    assert "event: error" in r.text
    assert "provider exploded" in r.text


@pytest.mark.anyio
async def test_streaming_fallback_before_first_token():
    from app.agent.graph import _invoke_with_retry

    emitted: list[str] = []
    primary = _FailingThenFallbackLLM(should_fail=True)
    fallback = _FailingThenFallbackLLM(should_fail=False)
    resp, model_used = await _invoke_with_retry(primary, fallback, [], on_token=emitted.append)
    assert isinstance(resp, AIMessage)
    assert emitted == ["Fallback reply ok"]
    assert resp.content == "Fallback reply ok"
    assert model_used
