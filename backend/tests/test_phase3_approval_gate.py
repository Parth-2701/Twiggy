from __future__ import annotations

import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx2
import pytest
import uvicorn
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.graph import classify_user_reply, run_genie_turn
from app.database.connection import Base, build_engine, get_db
from app.database.models import Conversation, User
from app.main import create_app
from app.security import decode_access_token
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _ScriptedLLM:
    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)

    def bind_tools(self, _tools: list[Any]):
        return self

    async def ainvoke(self, _messages: list[BaseMessage]) -> AIMessage:
        assert self._responses, "ScriptedLLM ran out of scripted responses"
        return self._responses.pop(0)


@pytest.fixture(scope="module")
def live_env(tmp_path_factory: pytest.TempPathFactory):
    tmp = tmp_path_factory.mktemp("phase3_gate")
    db_file = tmp / "phase3.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with testing_session() as s:
        seed_database(s)

    orig_auth = mcp_auth_mod.SessionLocal
    orig_srv = mcp_server_mod.SessionLocal
    test_app = create_app()

    def _override():
        with testing_session() as s:
            yield s

    test_app.dependency_overrides[get_db] = _override
    mcp_auth_mod.SessionLocal = testing_session
    mcp_server_mod.SessionLocal = testing_session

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
    else:
        raise RuntimeError("Live server failed to start")

    yield base_url, testing_session

    server.should_exit = True
    thread.join(timeout=5.0)
    test_app.dependency_overrides.clear()
    mcp_auth_mod.SessionLocal = orig_auth
    mcp_server_mod.SessionLocal = orig_srv
    eng.dispose()


def _new_user_and_token(base_url: str, session_factory, *, diet="veg", allergens=None, city="Bengaluru"):
    tok = httpx2.post(
        f"{base_url}/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city},
        timeout=5.0,
    ).json()["token"]
    uid = decode_access_token(tok)["sub"]
    with session_factory() as db:
        user = db.get(User, uid)
    return user, tok


def test_consent_classifier_matrix():
    for yes_text in ("yes", "Yes!", "yes, please place the order", "confirm", "go ahead", "ok", "okay confirm"):
        assert classify_user_reply(yes_text) == "affirmative", yes_text
    for no_text in ("no", "nope", "no, don't place it", "cancel", "swap it", "yes, wait, make it two", "actually change it"):
        assert classify_user_reply(no_text) == "negative", no_text
    for amb_text in ("yes?", "how spicy is it?", "looks nice", "hmmm", "tell me more", ""):
        assert classify_user_reply(amb_text) == "ambiguous", amb_text


@pytest.mark.anyio
async def test_gate_blocks_premature_negative_ambiguous_forged_and_expired(live_env):
    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"
    user, tok = _new_user_and_token(base_url, sf)

    # 1. Same-turn preview_order -> place_order must be BLOCKED by agent_approval_gate
    llm_premature = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "t1"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "t2"}]),
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": "conf_guess"}, "id": "t3"}]),
            AIMessage(content="Please confirm if you'd like me to place this order."),
        ]
    )
    with sf() as db:
        r1 = await run_genie_turn(db, user, message="order D0001", bearer_token=tok, mcp_url=mcp_url, llm=llm_premature)
    place_ev = next(tc for tc in r1["tool_calls"] if tc["tool_name"] == "place_order")
    assert place_ev["is_error"] is True
    assert place_ev["output"]["blocked_by"] == "agent_approval_gate"
    assert place_ev["output"]["code"] == "APPROVAL_REQUIRED"
    assert r1["state"]["last_order_id"] is None if "last_order_id" in r1["state"] else True
    conv_id = r1["conversation_id"]
    conf_id = r1["state"]["pending_confirmation_id"]
    assert conf_id

    # 2. Ambiguous reply blocks place_order while preserving pending preview
    llm_amb = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": conf_id}, "id": "t4"}]),
            AIMessage(content="Could you confirm with 'yes' if you want me to place the order?"),
        ]
    )
    with sf() as db:
        r_amb = await run_genie_turn(db, user, message="how spicy is it?", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm_amb)
    assert r_amb["tool_calls"][0]["is_error"] is True
    assert r_amb["tool_calls"][0]["output"]["code"] == "APPROVAL_REQUIRED"
    assert r_amb["state"]["pending_confirmation_id"] == conf_id

    # 3. Affirmative reply with forged confirmation_id is blocked
    llm_forged = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": "conf_forged"}, "id": "t5"}]),
            AIMessage(content="Invalid confirmation."),
        ]
    )
    with sf() as db:
        r_forged = await run_genie_turn(db, user, message="yes", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm_forged)
    assert r_forged["tool_calls"][0]["is_error"] is True
    assert r_forged["tool_calls"][0]["output"]["code"] == "INVALID_CONFIRMATION"

    # 4. Negative reply invalidates pending confirmation AND blocks place_order
    llm_neg = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": conf_id}, "id": "t6"}]),
            AIMessage(content="Okay, cancelled placing the order."),
        ]
    )
    with sf() as db:
        r_neg = await run_genie_turn(db, user, message="no, don't place it", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm_neg)
    assert r_neg["tool_calls"][0]["is_error"] is True
    assert r_neg["state"]["pending_confirmation_id"] is None

    # 5. Fresh preview -> expire meta timestamp -> affirmative reply blocked
    llm_prev = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "t7"}]),
            AIMessage(content="Preview ready."),
        ]
    )
    with sf() as db:
        r_prev = await run_genie_turn(db, user, message="preview", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm_prev)
        conf_exp = r_prev["state"]["pending_confirmation_id"]
        c_row = db.get(Conversation, conv_id)
        st = dict(c_row.state)
        meta_copy = dict(st["meta"])
        meta_copy["pending_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        c_row.state = {"messages": list(st["messages"]), "meta": meta_copy}
        db.commit()

    llm_exp = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": conf_exp}, "id": "t8"}]),
            AIMessage(content="Expired."),
        ]
    )
    with sf() as db:
        r_exp = await run_genie_turn(db, user, message="yes", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm_exp)
    assert r_exp["tool_calls"][0]["is_error"] is True
    assert r_exp["tool_calls"][0]["output"]["code"] == "CONFIRMATION_EXPIRED"


@pytest.mark.anyio
async def test_high_value_3_turn_gate_and_budget_propagation(live_env):
    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    # Part A: High-value 3-turn enforcement (> ₹2,000)
    user_hv, tok_hv = _new_user_and_token(base_url, sf)
    llm_t1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 7}, "id": "h1"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "h2"}]),
            AIMessage(content="", tool_calls=[{"name": "acknowledge_high_value_order", "args": {"confirmation_id": "x"}, "id": "h3"}]),
            AIMessage(content="Total is ₹2,401 (> ₹2,000). Confirm?"),
        ]
    )
    with sf() as db:
        t1 = await run_genie_turn(db, user_hv, message="order 7 D0001", bearer_token=tok_hv, mcp_url=mcp_url, llm=llm_t1)
    assert t1["state"]["high_value_ack_stage"] == "warned"
    hv_conf = t1["state"]["pending_confirmation_id"]
    conv_hv = t1["conversation_id"]
    assert t1["tool_calls"][2]["is_error"] is True
    assert t1["tool_calls"][2]["output"]["blocked_by"] == "agent_approval_gate"

    # Turn 2: First "yes" -> gate MUST block both ack & place_order; stage moves to reconfirm_requested
    llm_t2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "acknowledge_high_value_order", "args": {"confirmation_id": hv_conf}, "id": "h4"}]),
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": hv_conf}, "id": "h5"}]),
            AIMessage(content="Double-checking: ₹2,401 exceeds ₹2,000. Are you sure?"),
        ]
    )
    with sf() as db:
        t2 = await run_genie_turn(db, user_hv, message="yes", bearer_token=tok_hv, conversation_id=conv_hv, mcp_url=mcp_url, llm=llm_t2)
    assert t2["tool_calls"][0]["output"]["code"] == "HIGH_VALUE_RECONFIRM_REQUIRED"
    assert t2["tool_calls"][1]["output"]["code"] == "HIGH_VALUE_ACK_REQUIRED"
    assert t2["state"]["high_value_ack_stage"] == "reconfirm_requested"

    # Turn 3: Second "yes" -> ack then place_order succeed!
    llm_t3 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "acknowledge_high_value_order", "args": {"confirmation_id": hv_conf}, "id": "h6"}]),
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": hv_conf}, "id": "h7"}]),
            AIMessage(content="Order placed!"),
        ]
    )
    with sf() as db:
        t3 = await run_genie_turn(db, user_hv, message="yes definitely", bearer_token=tok_hv, conversation_id=conv_hv, mcp_url=mcp_url, llm=llm_t3)
    assert t3["state"]["last_order_id"] is not None
    assert t3["cart"]["items"] == []

    # Part B: Active budget constraint persisted from text & injected even when LLM omits max_total
    user_b, tok_b = _new_user_and_token(base_url, sf, allergens=["peanut"])
    llm_b1 = _ScriptedLLM(
        [
            # Intentionally omits max_total!
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D2114", "quantity": 1}, "id": "b1"}]),
            AIMessage(content="Added D2114 (₹272)."),
        ]
    )
    with sf() as db:
        rb1 = await run_genie_turn(
            db, user_b, message="order something spicy under ₹300", bearer_token=tok_b, mcp_url=mcp_url, llm=llm_b1
        )
    assert rb1["state"]["active_budget"] == 300
    assert rb1["cart"]["active_budget"] == 300
    assert rb1["cart"]["total"] == 272

    llm_b2 = _ScriptedLLM(
        [
            # Intentionally omits max_total on "make it two" -> must still be blocked at ₹300!
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D2114", "quantity": 2}, "id": "b2"}]),
            AIMessage(content="Two would cost ₹544, exceeding your ₹300 budget."),
        ]
    )
    with sf() as db:
        rb2 = await run_genie_turn(
            db,
            user_b,
            message="make it two",
            bearer_token=tok_b,
            conversation_id=rb1["conversation_id"],
            mcp_url=mcp_url,
            llm=llm_b2,
        )
    assert rb2["tool_calls"][0]["is_error"] is True
    assert rb2["tool_calls"][0]["output"]["code"] == "BUDGET_EXCEEDED"
    assert rb2["cart"]["item_count"] == 1
    assert rb2["cart"]["total"] == 272
