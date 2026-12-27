from __future__ import annotations

import socket
import threading
import time
from typing import Any

import httpx2
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.graph import MAX_HISTORY_MESSAGES, run_genie_turn
from app.agent.mcp_client import open_mcp_session
from app.config import BACKEND_DIR, settings
from app.database.connection import Base, build_engine, get_db
from app.database.models import AgentEvent, Conversation, Order, OrderItem, User, UserMemory
from app.main import create_app
from app.security import utcnow
from app.services import memory_service
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CapturingLLM:
    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[Any]] = []
        self.bound_tool_names: list[str] = []

    def bind_tools(self, tools: list[Any]):
        self.bound_tool_names = [t.name for t in tools]
        return self

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.seen_messages.append(list(messages))
        return self._responses.pop(0) if self._responses else AIMessage(content="OK")


@pytest.fixture()
def thread_env(tmp_path, monkeypatch):
    db_file = tmp_path / "threads.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    eng = build_engine(db_url)
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as s:
        seed_database(s)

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
        yield base_url, db_url, sf
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        app.dependency_overrides.clear()
        mcp_auth_mod.SessionLocal = orig_auth
        mcp_server_mod.SessionLocal = orig_srv
        eng.dispose()


def _signup(base_url: str, email: str, *, diet: str = "veg", allergens: list[str] | None = None):
    r = httpx2.post(
        f"{base_url}/api/auth/signup",
        json={
            "email": email,
            "password": "Password123!",
            "name": email.split("@")[0],
            "diet": diet,
            "allergens": allergens or [],
            "city": "Bengaluru",
            "delivery_address": {"address": "12 MG Road, Bengaluru"},
        },
        timeout=5.0,
    )
    assert r.status_code == 201, r.text
    b = r.json()
    return b["token"], b["user"]


def test_migration_e5f6a7b8c9d0_backfills_legacy_conversations(tmp_path, monkeypatch):
    db_file = tmp_path / "mig_threads.db"
    url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setattr(settings, "database_url", url)

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    command.upgrade(cfg, "d4e5f6a7b8c9")

    eng_old = build_engine(url)
    with eng_old.begin() as conn:
        ts = utcnow().isoformat()
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, diet, allergens, city, default_budget, encrypted_gemini_api_key, is_eval, created_at, updated_at) "
                "VALUES ('u1', 'old@test.local', 'Old', 'hash', 'veg', '[]', 'Bengaluru', NULL, NULL, 0, :ts, :ts)"
            ),
            {"ts": ts},
        )
        conn.execute(
            text(
                "INSERT INTO conversations (id, user_id, state, created_at, updated_at) "
                "VALUES ('c1', 'u1', '{\"messages\": [], \"meta\": {}}', :ts, :ts)"
            ),
            {"ts": ts},
        )
    eng_old.dispose()

    command.upgrade(cfg, "head")
    eng_new = build_engine(url)
    assert "user_memories" in inspect(eng_new).get_table_names()
    with eng_new.connect() as conn:
        row = conn.execute(
            text("SELECT title, title_is_custom, memory_scope FROM conversations WHERE id = 'c1'")
        ).mappings().first()
        assert row["title"] == "New chat"
        assert row["title_is_custom"] in (0, False)
        assert row["memory_scope"] == "all_chats"
    eng_new.dispose()

    command.downgrade(cfg, "d4e5f6a7b8c9")
    eng_down = build_engine(url)
    assert "user_memories" not in inspect(eng_down).get_table_names()
    conv_cols = {c["name"] for c in inspect(eng_down).get_columns("conversations")}
    assert "memory_scope" not in conv_cols
    eng_down.dispose()


@pytest.mark.anyio
async def test_multi_thread_persistence_windowing_isolation_and_delete(thread_env):
    base_url, db_url, sf = thread_env
    mcp_url = f"{base_url}/mcp"

    tok_a, user_a_d = _signup(base_url, "alice_threads@test.local")
    tok_b, _ = _signup(base_url, "bob_threads@test.local")
    hdrs_a = {"Authorization": f"Bearer {tok_a}"}
    hdrs_b = {"Authorization": f"Bearer {tok_b}"}

    # 1. Create two independent conversations (default scope = all_chats)
    c1 = httpx2.post(f"{base_url}/api/conversations", headers=hdrs_a, json={}, timeout=5.0).json()
    c2 = httpx2.post(f"{base_url}/api/conversations", headers=hdrs_a, json={}, timeout=5.0).json()
    assert c1["memory_scope"] == "all_chats"
    assert c2["memory_scope"] == "all_chats"
    cid1, cid2 = c1["conversation_id"], c2["conversation_id"]

    with sf() as db:
        ua = db.get(User, user_a_d["user_id"])
        # Turn 1 on thread 1 triggers auto-title & creates tool event via view_cart
        llm1 = _CapturingLLM([
            AIMessage(content="", tool_calls=[{"name": "view_cart", "args": {}, "id": "v1"}]),
            AIMessage(content="Thread one first reply."),
        ])
        await run_genie_turn(db, ua, message="I like dosas for breakfast", bearer_token=tok_a, conversation_id=cid1, mcp_url=mcp_url, llm=llm1)

        # Turn 1 on thread 2 has separate history
        llm2 = _CapturingLLM([AIMessage(content="Thread two reply.")])
        await run_genie_turn(db, ua, message="Show biryani options", bearer_token=tok_a, conversation_id=cid2, mcp_url=mcp_url, llm=llm2)

    # 2. Conversation list shows both threads ordered by most recently updated (cid2 first)
    lst = httpx2.get(f"{base_url}/api/conversations", headers=hdrs_a, timeout=5.0).json()["conversations"]
    assert [x["conversation_id"] for x in lst] == [cid2, cid1]
    assert lst[1]["title"].startswith("I like dosas")
    assert len(lst[1]["title"]) <= 50

    # 3. Manual rename sets custom title & is NOT overwritten by subsequent messages
    ren = httpx2.patch(f"{base_url}/api/conversations/{cid1}", headers=hdrs_a, json={"title": "My Dosa Thread"}, timeout=5.0)
    assert ren.status_code == 200 and ren.json()["title"] == "My Dosa Thread" and ren.json()["title_is_custom"] is True

    # 4. Reopen older thread & add > MAX_HISTORY_MESSAGES: full transcript persisted, LLM bounded!
    with sf() as db:
        ua = db.get(User, user_a_d["user_id"])
        for i in range(15):
            llm_loop = _CapturingLLM([AIMessage(content=f"Reply {i}")])
            await run_genie_turn(db, ua, message=f"Msg {i}", bearer_token=tok_a, conversation_id=cid1, mcp_url=mcp_url, llm=llm_loop)

    detail1 = httpx2.get(f"{base_url}/api/conversations/{cid1}", headers=hdrs_a, timeout=5.0).json()
    assert detail1["title"] == "My Dosa Thread"
    assert len(detail1["messages"]) == 32  # 16 turns * 2 (FULL transcript preserved!)
    # LLM on last turn received only bounded recent window (+ 1 system + 1 new human)
    assert len(llm_loop.seen_messages[0]) <= MAX_HISTORY_MESSAGES + 2
    assert isinstance(llm_loop.seen_messages[0][1], HumanMessage)

    # 5. Simulate backend restart: fresh engine & session still read full threads
    fresh_eng = build_engine(db_url)
    FreshSF = sessionmaker(bind=fresh_eng, autoflush=False, expire_on_commit=False)
    with FreshSF() as fdb:
        reopened = fdb.get(Conversation, cid1)
        assert reopened is not None and reopened.title == "My Dosa Thread"
        assert len(reopened.state["messages"]) == 32
    fresh_eng.dispose()

    # 6. Pending confirmation metadata does NOT transfer across conversations
    with sf() as db:
        ua = db.get(User, user_a_d["user_id"])
        httpx2.post(f"{base_url}/api/cart/items", headers=hdrs_a, json={"dish_id": "D0001", "quantity": 1}, timeout=5.0)
        llm_prev = _CapturingLLM([
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "p1"}]),
            AIMessage(content="Preview ready."),
        ])
        rp = await run_genie_turn(db, ua, message="preview", bearer_token=tok_a, conversation_id=cid1, mcp_url=mcp_url, llm=llm_prev)
        assert rp["state"].get("pending_confirmation_id") is not None
        d2 = httpx2.get(f"{base_url}/api/conversations/{cid2}", headers=hdrs_a, timeout=5.0).json()
        assert d2["meta"].get("pending_confirmation_id") is None

    # 7. User B cannot list, fetch, rename, or delete User A's thread
    assert httpx2.get(f"{base_url}/api/conversations", headers=hdrs_b, timeout=5.0).json()["conversations"] == []
    assert httpx2.get(f"{base_url}/api/conversations/{cid1}", headers=hdrs_b, timeout=5.0).status_code == 404
    assert httpx2.patch(f"{base_url}/api/conversations/{cid1}", headers=hdrs_b, json={"title": "Hacked"}, timeout=5.0).status_code == 404
    assert httpx2.delete(f"{base_url}/api/conversations/{cid1}", headers=hdrs_b, timeout=5.0).status_code == 404

    # 8. Delete cid1: removes its Conversation & AgentEvents ONLY; preserves cid2 & UserMemory!
    mem_before = httpx2.get(f"{base_url}/api/memories", headers=hdrs_a, timeout=5.0).json()["memories"]
    assert any("dosa" in m["memory_value"].lower() for m in mem_before)

    del_res = httpx2.delete(f"{base_url}/api/conversations/{cid1}", headers=hdrs_a, timeout=5.0)
    assert del_res.status_code == 200
    with sf() as db:
        assert db.get(Conversation, cid1) is None
        assert db.scalars(select(AgentEvent).where(AgentEvent.conversation_id == cid1)).all() == []
        assert db.get(Conversation, cid2) is not None
    mem_after = httpx2.get(f"{base_url}/api/memories", headers=hdrs_a, timeout=5.0).json()["memories"]
    assert len(mem_after) == len(mem_before)


@pytest.mark.anyio
async def test_long_term_memory_and_thread_only_isolation(thread_env):
    base_url, _, sf = thread_env
    mcp_url = f"{base_url}/mcp"

    tok_a, user_a_d = _signup(base_url, "mem_alice@test.local", diet="veg", allergens=["peanut"])
    tok_b, _ = _signup(base_url, "mem_bob@test.local", diet="nonveg", allergens=[])
    hdrs_a = {"Authorization": f"Bearer {tok_a}"}
    hdrs_b = {"Authorization": f"Bearer {tok_b}"}

    # 1. Deterministic extraction unit checks (English + Hinglish + secret/casual rejection)
    assert memory_service.extract_long_term_memories("Order a paneer biryani") == []
    assert memory_service.extract_long_term_memories("I like dosas and my api_key is AIza1234567890abcd") == []
    assert any(m["category"] == "favourite_cuisine" for m in memory_service.extract_long_term_memories("I usually prefer South Indian food"))
    assert any(m["category"] == "favourite_restaurant" for m in memory_service.extract_long_term_memories("My favourite restaurant is Meghana's"))
    assert any(m["category"] == "spice_preference" for m in memory_service.extract_long_term_memories("Mujhe kam tikha pasand hai"))
    assert any(m["category"] == "sweetness_preference" for m in memory_service.extract_long_term_memories("Mujhe zyada meetha nahi pasand"))
    assert any(m["category"] == "favourite_dish" for m in memory_service.extract_long_term_memories("Mujhe dosa pasand hai"))

    # Seed one completed past order for Alice (order-history preference check)
    with sf() as db:
        ua = db.get(User, user_a_d["user_id"])
        now = utcnow()
        o = Order(
            user_id=ua.id, restaurant_id="R001", status="DELIVERED", total=343, eta_minutes=30,
            address_snapshot={"address": "BLR", "city": "Bengaluru", "latitude": 12.97, "longitude": 77.59},
            placed_at=now, updated_at=now,
        )
        db.add(o)
        db.flush()
        db.add(OrderItem(order_id=o.id, dish_id="D0001", dish_name_snapshot="Mysore Masala Dosa", quantity=1, price_snapshot=343))
        db.commit()

        # 2. Save explicit preferences in conversation 1
        llm1 = _CapturingLLM([AIMessage(content="Got it!")])
        r1 = await run_genie_turn(
            db, ua, message="I like dosas. I don't like very spicy food.", bearer_token=tok_a, mcp_url=mcp_url, llm=llm1
        )
        cid1 = r1["conversation_id"]

        # 3. Conversation 2 (default all_chats) retrieves saved memories + past order summary
        llm2 = _CapturingLLM([AIMessage(content="Sure, here are mild dosas!")])
        await run_genie_turn(db, ua, message="suggest dinner", bearer_token=tok_a, mcp_url=mcp_url, llm=llm2)
        sys2 = llm2.seen_messages[0][0].content
        assert "Likes dosas" in sys2
        assert "Prefers mild spice" in sys2
        assert "Mysore Masala Dosa" in sys2
        assert "get_past_preferences" in llm2.bound_tool_names

        # 4. Preference correction: "I don't like dosas" replaces "Likes dosas"
        llm_fix = _CapturingLLM([AIMessage(content="Updated.")])
        await run_genie_turn(db, ua, message="I don't like dosas", bearer_token=tok_a, conversation_id=cid1, mcp_url=mcp_url, llm=llm_fix)
        mems = memory_service.list_user_memories(db, ua)
        vals = [m["memory_value"] for m in mems]
        assert "Dislikes dosas" in vals
        assert "Likes dosas" not in vals

        # 5. Thread-only command takes effect ON THAT EXACT SAME TURN!
        llm_to = _CapturingLLM([
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0010", "quantity": 1}, "id": "alg1"}]),
            AIMessage(content="OK, fresh thread only."),
        ])
        r_to = await run_genie_turn(
            db, ua, message="Consider this chat only. Remember I like idli.", bearer_token=tok_a, mcp_url=mcp_url, llm=llm_to
        )
        tid = r_to["conversation_id"]
        assert r_to["memory_scope"] == "thread_only"
        assert r_to["effective_memory_scope"] == "thread_only"
        assert "This chat only" in r_to["reply"]
        sys_to = llm_to.seen_messages[0][0].content
        assert "Dislikes dosas" not in sys_to
        assert "Mysore Masala Dosa" not in sys_to
        assert "get_past_preferences" not in llm_to.bound_tool_names
        # Does NOT write new long-term memories from thread_only mode
        assert not any("idli" in m["memory_value"].lower() for m in memory_service.list_user_memories(db, ua))
        # Profile peanut allergen STILL enforced in thread_only mode!
        assert r_to["tool_calls"][0]["is_error"] is True
        assert r_to["tool_calls"][0]["output"]["code"] == "ALLERGEN_VIOLATION"

        # 6. Current thread's own short-term history STILL works in thread_only mode
        llm_to2 = _CapturingLLM([AIMessage(content="You mentioned idli earlier in this chat.")])
        await run_genie_turn(db, ua, message="what did I just mention?", bearer_token=tok_a, conversation_id=tid, mcp_url=mcp_url, llm=llm_to2)
        assert any("idli" in str(m.content).lower() for m in llm_to2.seen_messages[0][1:-1])

        # 7. Switching back via natural language restores cross-chat retrieval on that same turn
        llm_back = _CapturingLLM([AIMessage(content="Back to all chats.")])
        r_back = await run_genie_turn(
            db, ua, message="Use my previous chats again", bearer_token=tok_a, conversation_id=tid, mcp_url=mcp_url, llm=llm_back
        )
        assert r_back["memory_scope"] == "all_chats"
        assert "Dislikes dosas" in llm_back.seen_messages[0][0].content
        assert "get_past_preferences" in llm_back.bound_tool_names

        # 8. One-turn suppression does NOT mutate persistent memory_scope
        llm_once = _CapturingLLM([AIMessage(content="Suppressed for this turn.")])
        r_once = await run_genie_turn(
            db, ua, message="For this answer only, do not use previous chats", bearer_token=tok_a, conversation_id=tid, mcp_url=mcp_url, llm=llm_once
        )
        assert r_once["memory_scope"] == "all_chats"
        assert r_once["effective_memory_scope"] == "thread_only"
        assert "Dislikes dosas" not in llm_once.seen_messages[0][0].content
        assert "get_past_preferences" not in llm_once.bound_tool_names

        # External /mcp STILL exposes get_past_preferences untouched!
        async with (await open_mcp_session(mcp_url, tok_a)) as sess:
            ext_names = {t.name for t in (await sess.list_tools()).tools}
            assert "get_past_preferences" in ext_names

    # 9. Bob has zero access to Alice's memories
    assert httpx2.get(f"{base_url}/api/memories", headers=hdrs_b, timeout=5.0).json()["memories"] == []
    alice_mems = httpx2.get(f"{base_url}/api/memories", headers=hdrs_a, timeout=5.0).json()["memories"]
    assert len(alice_mems) >= 1
    first_id = alice_mems[0]["id"]
    assert httpx2.delete(f"{base_url}/api/memories/{first_id}", headers=hdrs_b, timeout=5.0).status_code == 404

    # 10. Deleting a memory removes it cleanly; clear removes the rest
    assert httpx2.delete(f"{base_url}/api/memories/{first_id}", headers=hdrs_a, timeout=5.0).status_code == 200
    assert httpx2.delete(f"{base_url}/api/memories", headers=hdrs_a, timeout=5.0).status_code == 200
    assert httpx2.get(f"{base_url}/api/memories", headers=hdrs_a, timeout=5.0).json()["memories"] == []

    # 11. Hinglish mode-switching commands detected deterministically
    assert memory_service.detect_memory_mode_command("Sirf is chat ko consider karo") == "thread_only"
    assert memory_service.detect_memory_mode_command("Purani chats ko ignore karo") == "thread_only"
    assert memory_service.detect_memory_mode_command("Meri purani preferences bhi consider karna") == "all_chats"
    assert memory_service.detect_memory_mode_command("Is jawab ke liye purani chats mat use karna") == "thread_only_once"
    assert memory_service.detect_memory_mode_command("Order a spicy masala dosa under 300") is None
