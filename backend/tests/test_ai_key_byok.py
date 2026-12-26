from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any

import httpx2
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from langchain_core.messages import AIMessage
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent import graph as graph_mod
from app.config import BACKEND_DIR, settings
from app.database.connection import Base, build_engine, get_db
from app.database.models import AgentEvent, Conversation, User
from app.main import create_app
from app.security import decode_access_token
from app.services import ai_key_service
from app.services.policy_engine import PolicyError
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeLLM:
    def __init__(self, reply_text: str = "OK", *, error: Exception | None = None) -> None:
        self.reply_text = reply_text
        self.error = error

    def bind_tools(self, _tools: list[Any]):
        return self

    async def ainvoke(self, _messages: list[Any]) -> AIMessage:
        if self.error is not None:
            raise self.error
        return AIMessage(content=self.reply_text)


@pytest.fixture()
def byok_env(tmp_path, monkeypatch):
    db_file = tmp_path / "byok.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as s:
        seed_database(s)

    fernet_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setattr(settings, "user_api_key_encryption_key", fernet_key)
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaSharedServerKeyForTests12345")
    monkeypatch.setattr(settings, "gemini_model", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "gemini_fallback_model", "gemini-3.1-flash-lite")

    orig_auth = mcp_auth_mod.SessionLocal
    orig_srv = mcp_server_mod.SessionLocal
    app = create_app()

    def _override_db():
        with sf() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    mcp_auth_mod.SessionLocal = sf
    mcp_server_mod.SessionLocal = sf

    port = _find_free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(settings, "mcp_base_url", f"{base_url}/mcp")

    try:
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                if httpx2.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        yield base_url, sf, fernet_key
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        app.dependency_overrides.clear()
        mcp_auth_mod.SessionLocal = orig_auth
        mcp_server_mod.SessionLocal = orig_srv
        eng.dispose()


def _signup(base_url: str, email: str) -> tuple[str, dict[str, Any]]:
    r = httpx2.post(
        f"{base_url}/api/auth/signup",
        json={
            "email": email,
            "password": "Password123!",
            "name": email.split("@")[0],
            "diet": "veg",
            "allergens": [],
            "city": "Bengaluru",
            "delivery_address": {"address": "12 MG Road, Bengaluru"},
        },
        timeout=5.0,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    return body["token"], body["user"]


def test_migration_d4e5f6a7b8c9_preserves_users(tmp_path, monkeypatch):
    db_file = tmp_path / "mig_byok.db"
    url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setattr(settings, "database_url", url)

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    command.upgrade(cfg, "c3d4e5f6a7b8")
    eng = build_engine(url)
    assert "encrypted_gemini_api_key" not in {c["name"] for c in inspect(eng).get_columns("users")}
    eng.dispose()

    command.upgrade(cfg, "head")
    eng = build_engine(url)
    assert "encrypted_gemini_api_key" in {c["name"] for c in inspect(eng).get_columns("users")}
    eng.dispose()

    command.downgrade(cfg, "c3d4e5f6a7b8")
    eng = build_engine(url)
    assert "encrypted_gemini_api_key" not in {c["name"] for c in inspect(eng).get_columns("users")}
    eng.dispose()


@pytest.mark.anyio
async def test_shared_default_personal_override_delete_isolation_and_encryption(byok_env, monkeypatch, caplog):
    base_url, sf, _ = byok_env
    caplog.set_level(logging.DEBUG)

    tok_a, user_a = _signup(base_url, "alice_byok@test.local")
    tok_b, user_b = _signup(base_url, "bob_byok@test.local")
    hdrs_a = {"Authorization": f"Bearer {tok_a}"}
    hdrs_b = {"Authorization": f"Bearer {tok_b}"}

    personal_key_a = "AIzaAlicePersonalSecretKey987654"
    calls: list[tuple[str | None, str]] = []

    def _fake_build(model_name: str | None = None, *, api_key: str):
        calls.append((model_name, api_key))
        return _FakeLLM("Hello from fake Gemini!")

    monkeypatch.setattr(graph_mod, "build_default_llm", _fake_build)

    # 1. Default status uses shared server key; no key in JWT or profile
    s_init = httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs_a, timeout=5.0)
    assert s_init.status_code == 200
    assert s_init.json() == {
        "provider": "gemini",
        "active_key_source": "shared",
        "personal_key_configured": False,
        "shared_key_available": True,
    }
    assert "encrypted_gemini_api_key" not in httpx2.get(f"{base_url}/api/profile", headers=hdrs_a, timeout=5.0).text
    assert "gemini" not in str(decode_access_token(tok_a)).lower()

    # 2. Without personal key, chat uses shared key for BOTH primary and fallback models
    r_shared = httpx2.post(f"{base_url}/api/chat", headers=hdrs_a, json={"message": "hi", "stream": False}, timeout=15.0)
    assert r_shared.status_code == 200, r_shared.text
    assert calls == [
        ("gemini-3.5-flash-lite", "AIzaSharedServerKeyForTests12345"),
        ("gemini-3.1-flash-lite", "AIzaSharedServerKeyForTests12345"),
    ]
    calls.clear()

    # 3. Save personal key -> encrypted in DB (never plaintext), never returned by GET/PUT
    put_a = httpx2.put(
        f"{base_url}/api/ai-settings/gemini-key",
        headers=hdrs_a,
        json={"api_key": personal_key_a},
        timeout=10.0,
    )
    assert put_a.status_code == 200, put_a.text
    assert put_a.json() == {
        "provider": "gemini",
        "active_key_source": "personal",
        "personal_key_configured": True,
        "shared_key_available": True,
    }
    assert personal_key_a not in put_a.text
    assert personal_key_a[:12] not in put_a.text
    assert calls == [("gemini-3.5-flash-lite", personal_key_a)]
    calls.clear()

    with sf() as db:
        ua = db.get(User, user_a["user_id"])
        assert ua is not None and ua.encrypted_gemini_api_key is not None
        assert personal_key_a not in ua.encrypted_gemini_api_key
        assert ai_key_service.decrypt_user_api_key(ua.encrypted_gemini_api_key) == personal_key_a

    get_a = httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs_a, timeout=5.0)
    assert get_a.status_code == 200 and personal_key_a not in get_a.text
    assert get_a.json()["active_key_source"] == "personal"

    # 4. User B is completely isolated (sees shared, deleting B's key does not affect A)
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs_b, timeout=5.0).json()["active_key_source"] == "shared"
    httpx2.delete(f"{base_url}/api/ai-settings/gemini-key", headers=hdrs_b, timeout=5.0)
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs_a, timeout=5.0).json()["personal_key_configured"] is True

    # 5. User A's chat uses personal key for BOTH primary and fallback models
    r_pers = httpx2.post(f"{base_url}/api/chat", headers=hdrs_a, json={"message": "hi again", "stream": True}, timeout=15.0)
    assert r_pers.status_code == 200
    assert personal_key_a not in r_pers.text
    assert calls == [
        ("gemini-3.5-flash-lite", personal_key_a),
        ("gemini-3.1-flash-lite", personal_key_a),
    ]
    calls.clear()

    # Check DB conversations & events + logs contain NO plaintext key
    with sf() as db:
        for conv in db.query(Conversation).all():
            assert personal_key_a not in str(conv.state)
        for ev in db.query(AgentEvent).all():
            assert personal_key_a not in str(ev.input_payload)
            assert personal_key_a not in str(ev.output_payload)
    assert personal_key_a not in caplog.text

    # 6. Deleting personal key restores shared key usage automatically
    del_a = httpx2.delete(f"{base_url}/api/ai-settings/gemini-key", headers=hdrs_a, timeout=5.0)
    assert del_a.status_code == 200
    assert del_a.json()["active_key_source"] == "shared"
    assert del_a.json()["personal_key_configured"] is False

    r_back = httpx2.post(f"{base_url}/api/chat", headers=hdrs_a, json={"message": "back to shared", "stream": False}, timeout=15.0)
    assert r_back.status_code == 200
    assert calls == [
        ("gemini-3.5-flash-lite", "AIzaSharedServerKeyForTests12345"),
        ("gemini-3.1-flash-lite", "AIzaSharedServerKeyForTests12345"),
    ]


@pytest.mark.anyio
async def test_invalid_keys_missing_keys_decrypt_failure_and_error_redaction(byok_env, monkeypatch):
    base_url, sf, _ = byok_env
    orig_build = graph_mod.build_default_llm
    tok, user = _signup(base_url, "edge_byok@test.local")
    hdrs = {"Authorization": f"Bearer {tok}"}

    # 1. Format checks reject empty / whitespace / short keys without calling Gemini
    for bad in ("", "   ", "short", "AIzaHas Space Inside123456"):
        resp = httpx2.put(f"{base_url}/api/ai-settings/gemini-key", headers=hdrs, json={"api_key": bad}, timeout=5.0)
        assert resp.status_code == 422
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs, timeout=5.0).json()["personal_key_configured"] is False

    # 2. Provider rejection does not persist the invalid key or echo it back
    bad_provider_key = "AIzaRejectedKeyEchoedByProvider999"

    def _reject_build(_model_name: str | None = None, *, api_key: str):
        return _FakeLLM(error=RuntimeError(f"400 API_KEY_INVALID for key {api_key}"))

    monkeypatch.setattr(graph_mod, "build_default_llm", _reject_build)
    r_bad = httpx2.put(f"{base_url}/api/ai-settings/gemini-key", headers=hdrs, json={"api_key": bad_provider_key}, timeout=5.0)
    assert r_bad.status_code == 400
    assert r_bad.json()["error"]["code"] == "INVALID_API_KEY"
    assert bad_provider_key not in r_bad.text
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs, timeout=5.0).json()["personal_key_configured"] is False

    # 3. Missing USER_API_KEY_ENCRYPTION_KEY blocks personal storage while shared key keeps working
    monkeypatch.setattr(settings, "user_api_key_encryption_key", "")
    r_no_enc = httpx2.put(
        f"{base_url}/api/ai-settings/gemini-key",
        headers=hdrs,
        json={"api_key": "AIzaValidLookingKey1234567890"},
        timeout=5.0,
    )
    assert r_no_enc.status_code == 503
    assert r_no_enc.json()["error"]["code"] == "ENCRYPTION_NOT_CONFIGURED"

    monkeypatch.setattr(graph_mod, "build_default_llm", lambda _m=None, *, api_key: _FakeLLM("Shared ok"))
    assert httpx2.post(f"{base_url}/api/chat", headers=hdrs, json={"message": "hi", "stream": False}, timeout=10.0).status_code == 200

    # 4. Corrupted ciphertext fails closed (never falls back silently to shared key)
    monkeypatch.setattr(settings, "user_api_key_encryption_key", Fernet.generate_key().decode("utf-8"))
    with sf() as db:
        u = db.get(User, user["user_id"])
        u.encrypted_gemini_api_key = "not-valid-fernet-ciphertext"
        db.commit()

    r_corrupt = httpx2.post(f"{base_url}/api/chat", headers=hdrs, json={"message": "hi", "stream": False}, timeout=10.0)
    assert r_corrupt.status_code == 409
    assert r_corrupt.json()["error"]["code"] == "PERSONAL_KEY_DECRYPT_ERROR"

    # Remove corrupted key -> shared key resumes
    assert httpx2.delete(f"{base_url}/api/ai-settings/gemini-key", headers=hdrs, timeout=5.0).status_code == 200

    # 5. Missing both shared and personal key produces actionable 503 and status='none'
    monkeypatch.setattr(settings, "gemini_api_key", "")
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=hdrs, timeout=5.0).json()["active_key_source"] == "none"
    r_none = httpx2.post(f"{base_url}/api/chat", headers=hdrs, json={"message": "hi", "stream": False}, timeout=10.0)
    assert r_none.status_code == 503
    assert r_none.json()["error"]["code"] == "MISSING_API_KEY"

    # 6. Eval-token user continues to work without requiring a personal key
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaSharedEvalKey1234567890")
    eval_tok = httpx2.post(
        f"{base_url}/api/eval/token",
        json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
        timeout=5.0,
    ).json()["token"]
    eval_hdrs = {"Authorization": f"Bearer {eval_tok}"}
    assert httpx2.get(f"{base_url}/api/ai-settings", headers=eval_hdrs, timeout=5.0).json()["active_key_source"] == "shared"
    assert httpx2.post(f"{base_url}/api/chat", headers=eval_hdrs, json={"message": "hi", "stream": False}, timeout=10.0).status_code == 200

    # 7. SSE error messages scrub the effective key if an exception echoes it
    leaked_secret = "AIzaLeakTestKeyShouldBeScrubbed99"
    monkeypatch.setattr(settings, "gemini_api_key", leaked_secret)
    monkeypatch.setattr(graph_mod, "build_default_llm", lambda _m=None, *, api_key: _FakeLLM(error=RuntimeError(f"boom {api_key}")))
    r_sse = httpx2.post(f"{base_url}/api/chat", headers=eval_hdrs, json={"message": "hi", "stream": True}, timeout=10.0)
    assert r_sse.status_code == 200
    assert leaked_secret not in r_sse.text
    assert "[REDACTED]" in r_sse.text

    # 8. Unauthenticated access rejected on all 3 AI settings endpoints
    assert httpx2.get(f"{base_url}/api/ai-settings", timeout=5.0).status_code == 401
    assert httpx2.put(f"{base_url}/api/ai-settings/gemini-key", json={"api_key": "AIzaUnauthorized123456"}, timeout=5.0).status_code == 401
    assert httpx2.delete(f"{base_url}/api/ai-settings/gemini-key", timeout=5.0).status_code == 401

    # 9. build_default_llm refuses empty key directly
    with pytest.raises(ValueError, match="non-empty"):
        orig_build(api_key="   ")
