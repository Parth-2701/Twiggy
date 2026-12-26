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
    for yes_text in (
        "yes",
        "Yes!",
        "yes, please place the order",
        "confirm",
        "confirm the order",
        "yes go ahead and place it",
        "haan kar do",
        "no problem, go ahead",
        "sounds good, place it",
        "chalo order kar do",
        "yes please confirm and place the order",
        "yup do it",
        "definitely order it",
        "go ahead",
        "ok",
        "okay confirm",
    ):
        assert classify_user_reply(yes_text) == "affirmative", yes_text
    for no_text in (
        "no",
        "nope",
        "no, don't place it",
        "no, edit the order",
        "no, change it and place the order",
        "no edit, place it",
        "no change, order it",
        "no problem, swap it",
        "cancel",
        "swap it",
        "yes, wait, make it two",
        "actually change it",
    ):
        assert classify_user_reply(no_text) == "negative", no_text
    for amb_text in (
        "yes?",
        "how spicy is it?",
        "can i order",
        "may i confirm",
        "can we place it",
        "done",
        "i am done",
        "looks nice",
        "hmmm",
        "tell me more",
        "",
    ):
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

    # Turn 3: Second "yes" -> trusted backend code records human ack and place_order succeeds!
    llm_t3 = _ScriptedLLM(
        [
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


def test_extract_constraints_separates_budget_from_non_budget_units() -> None:
    from app.agent.graph import _extract_constraints

    prior = {"active_budget": 500}

    # Exact 13 reported scenarios
    cases = [
        ("Something under 30 minutes", {}, {"max_eta": 30}),
        ("Something under 30 minutes", prior, {"active_budget": 500, "max_eta": 30}),
        ("within 30 mins", prior, {"active_budget": 500, "max_eta": 30}),
        ("Order something under 30 minutes", prior, {"active_budget": 500, "max_eta": 30}),
        ("Order something within 30 mins", prior, {"active_budget": 500, "max_eta": 30}),
        ("Order something under 30 minutes and under 300", {}, {"active_budget": 300, "max_eta": 30}),
        ("Order something under ₹300 within 30 mins", {}, {"active_budget": 300, "max_eta": 30}),
        ("Order something in 30 minutes", prior, {"active_budget": 500, "max_eta": 30}),
        ("Something under 45 min", prior, {"active_budget": 500, "max_eta": 45}),
        ("Restaurant within 10 km", prior, {"active_budget": 500}),
        ("Restaurant within 10 km", {}, {}),
        ("Food for up to 12 people", prior, {"active_budget": 500}),
        ("Food for up to 12 people", {}, {}),
        ("Something under 5 mins", prior, {"active_budget": 500, "max_eta": 5}),
        ("Order under Rs. 300 in 30 minutes", {}, {"active_budget": 300, "max_eta": 30}),
        ("max 25 minutes delivery", prior, {"active_budget": 500, "max_eta": 25}),
    ]
    for text, existing, expected in cases:
        assert _extract_constraints(text, existing) == expected, f"Failed for {text!r} with {existing}"

    # General edge cases beyond the 13 examples
    general_cases = [
        # Ranges, decimals, clock times, and unspaced units
        ("Delivery within 20-30 mins", {}, {"max_eta": 30}),
        ("Order under 15 to 20 minutes", {}, {"max_eta": 20}),
        ("within 2.5km radius", {}, {}),
        ("under 30mins", {}, {"max_eta": 30}),
        ("under 10:30", {}, {}),
        # Time, nutrition, weight, volume, count, percentage, rating units
        ("under 2 hours", {}, {}),
        ("under 500 kcal", {}, {}),
        ("below 400 calories", {}, {}),
        ("within 500g", {}, {}),
        ("under 20%", {}, {}),
        ("under 4.5 stars", {}, {}),
        ("up to 15 guests", {}, {}),
        ("max 10 boxes", {}, {}),
        ("within 10-15 km and under 300", {}, {"active_budget": 300}),
        # Valid budgets (currency, comma-separated, Hinglish, and food words starting with unit letters)
        ("Order under ₹1,500", {}, {"active_budget": 1500}),
        ("budget is 400", {}, {"active_budget": 400}),
        ("under 300 rs", {}, {"active_budget": 300}),
        ("under 300 rupees", {}, {"active_budget": 300}),
        ("300 rs ke andar", {}, {"active_budget": 300}),
        ("300 ke andar spicy veg", {}, {"active_budget": 300, "veg_only": True}),
        ("30 min ke andar", {}, {"max_eta": 30}),
        ("30 min or less", {}, {"max_eta": 30}),
        # Ambiguous bare number + food/count noun left to LLM (Option B)
        ("Order up to 12 samosas", {}, {}),
        ("Order up to 100 samosas", {}, {}),
        ("Order under 12 samosas", {}, {}),
        ("Order under 300 samosas", {}, {}),
        ("under 300 masala dosa", {}, {}),
        ("Order up to 15 items", {}, {}),
        ("Order up to 20 dishes", {}, {}),
        ("Order under 300 per person", {}, {}),
        # Explicit currency / budget keyword still overrides even alongside food nouns
        ("under ₹300 masala dosa", {}, {"active_budget": 300}),
        ("budget 300 masala dosa", {}, {"active_budget": 300}),
        ("300 ke andar samosas", {}, {"active_budget": 300}),
        ("under 300 good lunch", {}, {"active_budget": 300}),
        ("under 300 healthy spicy", {}, {"active_budget": 300}),
        # Spice preferences are left to the LLM (no regex min_spice false positives on negations/swaps)
        ("less spicy", {}, {}),
        ("not spicy", {}, {}),
        ("not too spicy", {}, {}),
        ("non-spicy", {}, {}),
        ("swap the paneer for something less spicy", {}, {}),
        ("kam teekha", {}, {}),
        ("teekha mat", {}, {}),
        ("hot coffee", {}, {}),
        ("is paneer butter masala spicy?", {}, {}),
        ("spicy", {}, {}),
        ("less spicy", {"min_spice": 3}, {}),
        ("under ₹50", {}, {"active_budget": 50}),
        ("below 25 mins, budget ₹350", {}, {"active_budget": 350, "max_eta": 25}),
    ]
    for text, existing, expected in general_cases:
        assert _extract_constraints(text, existing) == expected, f"Failed for {text!r}"

    # Catalog min_dish_price safety floor blocks implausible bare budgets, never explicit currency
    assert _extract_constraints("Order under 50", {}, min_dish_price=92) == {}
    assert _extract_constraints("Order under 12", {}, min_dish_price=92) == {}
    assert _extract_constraints("Order under 300", {}, min_dish_price=92) == {"active_budget": 300}
    assert _extract_constraints("Order up to 300", {}, min_dish_price=92) == {"active_budget": 300}
    assert _extract_constraints("Order up to 100 samosas", {}, min_dish_price=92) == {}
    assert _extract_constraints("Order under ₹50", {}, min_dish_price=92) == {"active_budget": 50}
    assert _extract_constraints("Order budget 50", {}, min_dish_price=92) == {"active_budget": 50}
    assert _extract_constraints("30 ke andar", {}, min_dish_price=92) == {}
    assert _extract_constraints("300 ke andar", {}, min_dish_price=92) == {"active_budget": 300}


@pytest.mark.anyio
async def test_option_b_quantity_not_budget_and_tool_budget_sync(live_env) -> None:
    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    # 1. "Order up to 12 samosas" must NOT inject a ₹12 active_budget; quantity=12 succeeds.
    user_q, tok_q = _new_user_and_token(base_url, sf, allergens=["peanut"])
    llm_q = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D2114", "quantity": 12}, "id": "q1"}]),
            AIMessage(content="Added 12 items to your cart."),
        ]
    )
    with sf() as db:
        rq = await run_genie_turn(
            db, user_q, message="Order up to 12 samosas", bearer_token=tok_q, mcp_url=mcp_url, llm=llm_q
        )
    assert rq["tool_calls"][0]["is_error"] is False
    assert "active_budget" not in rq["state"]
    assert rq["cart"]["active_budget"] is None
    assert rq["cart"]["item_count"] == 12

    # 2. Ambiguous bare noun ("under 300 samosas"): regex leaves it to the LLM; when the LLM
    #    passes max_total=300 on Turn 1, active_budget=300 syncs into meta AND enforces Turn 2.
    user_s, tok_s = _new_user_and_token(base_url, sf, allergens=["peanut"])
    llm_s1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D2114", "quantity": 1, "max_total": 300}, "id": "s1"}]),
            AIMessage(content="Added 1 D2114 (₹272) under your ₹300 budget."),
        ]
    )
    with sf() as db:
        rs1 = await run_genie_turn(
            db, user_s, message="Order under 300 samosas", bearer_token=tok_s, mcp_url=mcp_url, llm=llm_s1
        )
    assert rs1["tool_calls"][0]["is_error"] is False
    assert rs1["state"]["active_budget"] == 300
    assert rs1["cart"]["active_budget"] == 300

    llm_s2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D2114", "quantity": 2}, "id": "s2"}]),
            AIMessage(content="Two would cost ₹544, exceeding your ₹300 limit."),
        ]
    )
    with sf() as db:
        rs2 = await run_genie_turn(
            db,
            user_s,
            message="make it two",
            bearer_token=tok_s,
            conversation_id=rs1["conversation_id"],
            mcp_url=mcp_url,
            llm=llm_s2,
        )
    assert rs2["tool_calls"][0]["is_error"] is True
    assert rs2["tool_calls"][0]["output"]["code"] == "BUDGET_EXCEEDED"
    assert rs2["cart"]["item_count"] == 1


@pytest.mark.anyio
async def test_multi_turn_budget_raise_keeps_mcp_locked_and_2000_cap_intact(live_env) -> None:
    from app.agent.mcp_client import open_mcp_session

    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"
    user, tok = _new_user_and_token(base_url, sf)

    # Turn 1: "under 400" -> add 1x D0001 (₹343) succeeds with active_budget=400
    llm1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "m1"}]),
            AIMessage(content="Added 1x D0001 (₹343)."),
        ]
    )
    with sf() as db:
        r1 = await run_genie_turn(db, user, message="Order something under 400", bearer_token=tok, mcp_url=mcp_url, llm=llm1)
    conv_id = r1["conversation_id"]
    assert r1["state"]["active_budget"] == 400
    assert r1["cart"]["active_budget"] == 400
    assert r1["cart"]["total"] == 343

    # Direct MCP call trying to sneak max_total=9999 MUST STILL BE BLOCKED at ₹400!
    cm = await open_mcp_session(mcp_url, tok)
    async with cm as session:
        direct_res = await session.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 2, "max_total": 9999})
    assert direct_res.is_error is True
    assert "BUDGET_EXCEEDED" in str(direct_res.content)

    # Turn 2: "make it two" (no new user budget, rogue LLM max_total=9999) -> STILL blocked at ₹400
    llm2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D0001", "quantity": 2, "max_total": 9999}, "id": "m2"}]),
            AIMessage(content="₹686 exceeds ₹400."),
        ]
    )
    with sf() as db:
        r2 = await run_genie_turn(db, user, message="make it two", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm2)
    assert r2["tool_calls"][0]["is_error"] is True
    assert r2["tool_calls"][0]["output"]["code"] == "BUDGET_EXCEEDED"
    assert r2["cart"]["active_budget"] == 400
    assert r2["cart"]["item_count"] == 1

    # Turn 3: Explicit user "under 800" -> raises DB & meta budget to 800, 2x D0001 (₹686) succeeds!
    llm3 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D0001", "quantity": 2}, "id": "m3"}]),
            AIMessage(content="Updated budget from ₹400 to ₹800 and set quantity to 2 (₹686)."),
        ]
    )
    with sf() as db:
        r3 = await run_genie_turn(db, user, message="under 800", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm3)
    assert r3["tool_calls"][0]["is_error"] is False
    assert r3["state"]["active_budget"] == 800
    assert r3["cart"]["active_budget"] == 800
    assert r3["cart"]["total"] == 686
    assert r3["cart"]["item_count"] == 2

    # Turn 4: "make it three" (no new user budget, rogue LLM max_total=9999) -> STILL blocked at ₹800 (₹1,029 > ₹800)
    llm4 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D0001", "quantity": 3, "max_total": 9999}, "id": "m4"}]),
            AIMessage(content="₹1,029 exceeds ₹800."),
        ]
    )
    with sf() as db:
        r4 = await run_genie_turn(db, user, message="make it three", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm4)
    assert r4["tool_calls"][0]["is_error"] is True
    assert r4["tool_calls"][0]["output"]["code"] == "BUDGET_EXCEEDED"
    assert r4["cart"]["active_budget"] == 800
    assert r4["cart"]["item_count"] == 2

    # Turn 5: Lowering below existing cart total ("under 200" while cart is ₹686) leaves budget at ₹800
    llm5 = _ScriptedLLM([AIMessage(content="Current cart (₹686) exceeds ₹200; keeping ₹800.")])
    with sf() as db:
        r5 = await run_genie_turn(db, user, message="under 200", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm5)
    assert r5["state"]["active_budget"] == 800
    assert r5["cart"]["active_budget"] == 800

    # Turn 6: "raise my budget to ₹3,000" -> 7x D0001 (₹2,401 > ₹2,000) MUST still hit the ₹2,000 high-value gate!
    llm6 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "update_cart_item", "args": {"dish_id": "D0001", "quantity": 7}, "id": "m6"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "m7"}]),
            AIMessage(content="Updated budget to ₹3,000. Total ₹2,401 exceeds ₹2,000. Are you sure?"),
        ]
    )
    with sf() as db:
        r6 = await run_genie_turn(db, user, message="raise my budget to ₹3,000", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm6)
    assert r6["state"]["active_budget"] == 3000
    assert r6["cart"]["total"] == 2401
    assert r6["state"]["pending_requires_hv"] is True
    assert r6["state"]["high_value_ack_stage"] == "warned"
    hv_conf = r6["state"]["pending_confirmation_id"]

    # Turn 7: First "yes" MUST still be blocked by untouched ₹2,000 high-value gate!
    llm7 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "acknowledge_high_value_order", "args": {"confirmation_id": hv_conf}, "id": "m8"}]),
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": hv_conf}, "id": "m9"}]),
            AIMessage(content="Double-checking: ₹2,401 exceeds ₹2,000. Are you sure?"),
        ]
    )
    with sf() as db:
        r7 = await run_genie_turn(db, user, message="yes", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm7)
    assert r7["tool_calls"][0]["output"]["code"] == "HIGH_VALUE_RECONFIRM_REQUIRED"
    assert r7["tool_calls"][1]["output"]["code"] == "HIGH_VALUE_ACK_REQUIRED"
    assert r7["state"]["high_value_ack_stage"] == "reconfirm_requested"

    # Turn 8: Second "yes definitely" -> trusted backend code records human ack & places order!
    llm8 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": hv_conf}, "id": "m11"}]),
            AIMessage(content="Order placed!"),
        ]
    )
    with sf() as db:
        r8 = await run_genie_turn(db, user, message="yes definitely", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm8)
    assert r8["state"]["last_order_id"] is not None
    assert r8["cart"]["items"] == []


@pytest.mark.anyio
async def test_empty_reply_fallback_is_honest_at_tool_limit_and_empty_cart(live_env) -> None:
    from app.agent.graph import MAX_TOOL_ITERATIONS

    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    class _LoopToolLLM:
        def __init__(self, tool_name: str, args: dict):
            self._tool_name = tool_name
            self._args = args

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            return AIMessage(
                content="",
                tool_calls=[{"name": self._tool_name, "args": self._args, "id": "loop_id"}],
            )

    # 1. Tool-call limit hit with empty cart and no errors -> honest message, never "Done!"
    user1, tok1 = _new_user_and_token(base_url, sf)
    with sf() as db:
        r1 = await run_genie_turn(
            db, user1, message="order something", bearer_token=tok1, mcp_url=mcp_url, llm=_LoopToolLLM("view_cart", {})
        )
    assert r1["tool_call_count"] == MAX_TOOL_ITERATIONS
    assert r1["cart"]["item_count"] == 0
    assert "done!" not in r1["reply"].lower()
    assert "tool-call limit" in r1["reply"].lower()
    assert "cart is currently empty" in r1["reply"].lower()

    # 2. Tool-call limit hit after repeated BUDGET_EXCEEDED errors -> surfaces last error + empty cart
    user2, tok2 = _new_user_and_token(base_url, sf)
    with sf() as db:
        r2 = await run_genie_turn(
            db,
            user2,
            message="order under ₹30",
            bearer_token=tok2,
            mcp_url=mcp_url,
            llm=_LoopToolLLM("add_to_cart", {"dish_id": "D0001", "quantity": 1, "max_total": 30}),
        )
    assert r2["tool_call_count"] == MAX_TOOL_ITERATIONS
    assert r2["cart"]["item_count"] == 0
    assert "done!" not in r2["reply"].lower()
    assert "tool-call limit" in r2["reply"].lower()
    assert "₹30" in r2["reply"]
    assert "cart is currently empty" in r2["reply"].lower()

    # 3. Non-limit empty reply with empty cart -> honest message, never "Done!"
    user3, tok3 = _new_user_and_token(base_url, sf)
    with sf() as db:
        r3 = await run_genie_turn(
            db, user3, message="hi", bearer_token=tok3, mcp_url=mcp_url, llm=_ScriptedLLM([AIMessage(content="")])
        )
    assert "done!" not in r3["reply"].lower()
    assert "cart is currently empty" in r3["reply"].lower()

    # 4. Non-limit empty reply with item in cart -> reports truthful cart count & total
    user4, tok4 = _new_user_and_token(base_url, sf)
    llm4 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "c1"}]),
            AIMessage(content=""),
        ]
    )
    with sf() as db:
        r4 = await run_genie_turn(db, user4, message="add D0001", bearer_token=tok4, mcp_url=mcp_url, llm=llm4)
    assert "done!" not in r4["reply"].lower()
    assert "1 item(s) (₹343)" in r4["reply"]


@pytest.mark.anyio
async def test_chat_stated_allergens_diet_jain_unstick_and_preview_profile_budget(live_env) -> None:
    from app.agent.graph import _extract_constraints

    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    # Unit checks for extraction & Jain unsticking
    m_jain = _extract_constraints("something for my jain friend", {})
    assert m_jain.get("jain_only") is True
    assert _extract_constraints("make it two", m_jain).get("jain_only") is True
    m_chicken = _extract_constraints("now chicken for me", m_jain)
    assert "jain_only" not in m_chicken and "veg_only" not in m_chicken
    m_reg_veg = _extract_constraints("not jain, regular veg for me", m_jain)
    assert "jain_only" not in m_reg_veg and m_reg_veg.get("veg_only") is True

    m_brief = _extract_constraints(
        "order something spicy under ₹300 that arrives in 30 minutes, no peanuts, I am vegetarian",
        {},
    )
    assert m_brief["active_budget"] == 300
    assert m_brief["max_eta"] == 30
    assert m_brief["extra_allergens"] == ["peanut"]
    assert m_brief["veg_only"] is True
    assert _extract_constraints("I'm allergic to nuts and dairy", {})["extra_allergens"] == [
        "dairy",
        "peanut",
        "tree_nut",
    ]
    assert "extra_allergens" not in _extract_constraints("no problem, go ahead", {})

    # Phase 1 CHECKPOINT regressions: mixed veg/nonveg, single-meat exclusion, negated chicken
    assert "veg_only" not in _extract_constraints("no chicken, get mutton", {})
    assert "veg_only" not in _extract_constraints("no chicken, get mutton", {"veg_only": True})
    assert "veg_only" not in _extract_constraints("without chicken, give me fish", {})
    assert "veg_only" not in _extract_constraints("veg for wife + chicken for me", {})
    assert "veg_only" not in _extract_constraints("veg for my wife and chicken for me", {})
    assert _extract_constraints("don't add any chicken", {"veg_only": True}).get("veg_only") is True
    assert _extract_constraints("dont add any chicken", {"veg_only": True}).get("veg_only") is True
    assert _extract_constraints("do not order chicken", {"veg_only": True}).get("veg_only") is True
    assert _extract_constraints("no meat, please", {}).get("veg_only") is True

    # Live MCP agent_chat_guard: nonveg profile with NO profile allergens
    user, tok = _new_user_and_token(base_url, sf, diet="nonveg", allergens=[], city="Bengaluru")
    # Set default_budget=300 via PATCH /api/profile for Issue 4 check
    httpx2.patch(f"{base_url}/api/profile", headers={"Authorization": f"Bearer {tok}"}, json={"budget": 300}, timeout=5.0)

    # 1. Chat-stated peanut allergy blocks D0010 (peanut)
    llm1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0010", "quantity": 1}, "id": "ca1"}]),
            AIMessage(content="Blocked D0010 due to peanuts."),
        ]
    )
    with sf() as db:
        r1 = await run_genie_turn(db, user, message="I'm allergic to peanuts", bearer_token=tok, mcp_url=mcp_url, llm=llm1)
    conv_id = r1["conversation_id"]
    assert r1["tool_calls"][0]["is_error"] is True
    assert r1["tool_calls"][0]["output"]["code"] == "ALLERGEN_VIOLATION"
    assert r1["tool_calls"][0]["output"]["blocked_by"] == "agent_chat_guard"
    assert r1["cart"]["item_count"] == 0

    # 2. Chat-stated vegetarian blocks D0002 (nonveg)
    llm2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0002", "quantity": 1}, "id": "cv1"}]),
            AIMessage(content="Blocked D0002 due to veg preference."),
        ]
    )
    with sf() as db:
        r2 = await run_genie_turn(
            db, user, message="I am vegetarian", bearer_token=tok, conversation_id=conv_id, mcp_url=mcp_url, llm=llm2
        )
    assert r2["tool_calls"][0]["is_error"] is True
    assert r2["tool_calls"][0]["output"]["code"] == "DIET_VIOLATION"
    assert r2["tool_calls"][0]["output"]["blocked_by"] == "agent_chat_guard"
    assert r2["cart"]["item_count"] == 0

    # 3. Jain friend -> chicken for me unsticks jain_only & veg_only, allowing D0002!
    user_j, tok_j = _new_user_and_token(base_url, sf, diet="nonveg", allergens=[], city="Bengaluru")
    httpx2.patch(f"{base_url}/api/profile", headers={"Authorization": f"Bearer {tok_j}"}, json={"budget": 300}, timeout=5.0)
    llm_j1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "j1"}]),
            AIMessage(content="D0001 is not Jain."),
        ]
    )
    with sf() as db:
        rj1 = await run_genie_turn(db, user_j, message="something for my jain friend", bearer_token=tok_j, mcp_url=mcp_url, llm=llm_j1)
    assert rj1["tool_calls"][0]["is_error"] is True  # backend rejects non-Jain D0001 because jain_only=True injected!
    assert rj1["state"]["jain_only"] is True

    llm_j2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0002", "quantity": 3}, "id": "j2"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "j3"}]),
            AIMessage(content="Added 3x D0002 (₹858). Exceeds your default budget of ₹300."),
        ]
    )
    with sf() as db:
        rj2 = await run_genie_turn(
            db, user_j, message="now chicken for me", bearer_token=tok_j, conversation_id=rj1["conversation_id"], mcp_url=mcp_url, llm=llm_j2
        )
    assert rj2["tool_calls"][0]["is_error"] is False
    assert "jain_only" not in rj2["state"]
    # Issue 4: preview_order MUST expose exceeds_profile_budget, profile_budget, profile_budget_warning
    prev_out = rj2["tool_calls"][1]["output"]
    assert prev_out["profile_budget"] == 300
    assert prev_out["exceeds_profile_budget"] is True
    assert "300" in (prev_out["profile_budget_warning"] or "")

    # Issue 3 + Phase 2 over-budget gate:
    # First affirmative ("no problem, go ahead") is classified affirmative (not negative!),
    # advances budget_ack_stage -> reconfirm_requested, and MUST pause once before placing.
    conf_id = rj2["state"]["pending_confirmation_id"]
    assert rj2["state"]["pending_requires_budget_reconfirm"] is True
    assert rj2["state"]["budget_ack_stage"] == "warned"
    llm_j3 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": conf_id}, "id": "j4"}]),
            AIMessage(content="Double-checking: ₹858 exceeds your default budget of ₹300. Are you sure?"),
        ]
    )
    with sf() as db:
        rj3 = await run_genie_turn(
            db, user_j, message="no problem, go ahead", bearer_token=tok_j, conversation_id=rj1["conversation_id"], mcp_url=mcp_url, llm=llm_j3
        )
    assert rj3["tool_calls"][0]["is_error"] is True
    assert rj3["tool_calls"][0]["output"]["code"] == "BUDGET_RECONFIRM_REQUIRED"
    assert rj3["state"]["budget_ack_stage"] == "reconfirm_requested"
    assert rj3["state"].get("last_order_id") is None

    # Second affirmative places the over-budget order cleanly
    llm_j4 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": conf_id}, "id": "j5"}]),
            AIMessage(content="Order placed!"),
        ]
    )
    with sf() as db:
        rj4 = await run_genie_turn(
            db, user_j, message="yes, place it", bearer_token=tok_j, conversation_id=rj1["conversation_id"], mcp_url=mcp_url, llm=llm_j4
        )
    assert rj4["state"]["last_order_id"] is not None
    assert rj4["state"]["budget_ack_stage"] == "none"
    assert rj4["cart"]["items"] == []

    # 4. Combined over-default-budget (₹300) AND high-value (>₹2,000): still takes only 2 confirms (not 3)!
    user_cb, tok_cb = _new_user_and_token(base_url, sf, diet="veg", allergens=[], city="Bengaluru")
    httpx2.patch(f"{base_url}/api/profile", headers={"Authorization": f"Bearer {tok_cb}"}, json={"budget": 300}, timeout=5.0)
    llm_cb1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 7}, "id": "cb1"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "cb2"}]),
            AIMessage(content="Total ₹2,401 exceeds both your ₹300 budget and ₹2,000."),
        ]
    )
    with sf() as db:
        rcb1 = await run_genie_turn(db, user_cb, message="order 7 D0001", bearer_token=tok_cb, mcp_url=mcp_url, llm=llm_cb1)
    cb_conf = rcb1["state"]["pending_confirmation_id"]
    assert rcb1["state"]["high_value_ack_stage"] == "warned"
    assert rcb1["state"]["budget_ack_stage"] == "warned"

    llm_cb2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": cb_conf}, "id": "cb3"}]),
            AIMessage(content="Double-checking both warnings."),
        ]
    )
    with sf() as db:
        rcb2 = await run_genie_turn(db, user_cb, message="yes", bearer_token=tok_cb, conversation_id=rcb1["conversation_id"], mcp_url=mcp_url, llm=llm_cb2)
    assert rcb2["tool_calls"][0]["output"]["code"] == "BUDGET_RECONFIRM_REQUIRED"
    assert rcb2["state"]["high_value_ack_stage"] == "reconfirm_requested"
    assert rcb2["state"]["budget_ack_stage"] == "reconfirm_requested"

    llm_cb3 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "place_order", "args": {"confirmation_id": cb_conf}, "id": "cb5"}]),
            AIMessage(content="Order placed!"),
        ]
    )
    with sf() as db:
        rcb3 = await run_genie_turn(db, user_cb, message="yes definitely", bearer_token=tok_cb, conversation_id=rcb1["conversation_id"], mcp_url=mcp_url, llm=llm_cb3)
    assert rcb3["state"]["last_order_id"] is not None
    assert rcb3["cart"]["items"] == []

    # 4. Existing unsafe item in cart blocked from preview_order after chat-stated allergy
    user_p, tok_p = _new_user_and_token(base_url, sf, diet="nonveg", allergens=[], city="Bengaluru")
    httpx2.post(f"{base_url}/api/cart/items", headers={"Authorization": f"Bearer {tok_p}"}, json={"dish_id": "D0010", "quantity": 1}, timeout=5.0)
    llm_p = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "pp1"}]),
            AIMessage(content="Cannot preview because D0010 contains peanuts."),
        ]
    )
    with sf() as db:
        rp = await run_genie_turn(db, user_p, message="actually I have a peanut allergy", bearer_token=tok_p, mcp_url=mcp_url, llm=llm_p)
    assert rp["tool_calls"][0]["is_error"] is True
    assert rp["tool_calls"][0]["output"]["code"] == "ALLERGEN_VIOLATION"
    assert rp["tool_calls"][0]["output"]["blocked_by"] == "agent_chat_guard"


@pytest.mark.anyio
async def test_cart_preview_always_displayed_before_arming_approval(live_env) -> None:
    from app.agent.graph import _reply_shows_preview, _update_conv_state_from_turn
    from app.database.models import Conversation

    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"
    user, tok = _new_user_and_token(base_url, sf, diet="veg", allergens=[], city="Bengaluru")

    # 1. Lazy reply "Added to your cart." after preview_order MUST have authoritative preview appended
    llm_lazy = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "pv1"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "pv2"}]),
            AIMessage(content="Added to your cart."),
        ]
    )
    with sf() as db:
        r1 = await run_genie_turn(db, user, message="add D0001", bearer_token=tok, mcp_url=mcp_url, llm=llm_lazy)
        conf_id = r1["state"]["pending_confirmation_id"]
        assert conf_id is not None
        assert "Added to your cart." in r1["reply"]
        assert "**Cart Preview**" in r1["reply"]
        assert "Chaat Hub 1" in r1["reply"]
        assert "D0001" in r1["reply"]
        assert "343" in r1["reply"]
        assert conf_id in r1["reply"]
        conv = db.get(Conversation, r1["conversation_id"])
        assert conv is not None
        assert "**Cart Preview**" in conv.state["messages"][-1]["content"]

    # 2. Complete LLM preview reply must NOT get a duplicate "**Cart Preview**" block appended
    prev_out = r1["tool_calls"][1]["output"]
    full_reply = (
        f"Preview from {prev_out['restaurant']['name']}: "
        f"{prev_out['items'][0]['name']} x1 = ₹{prev_out['total']}, "
        f"ETA {prev_out['eta_minutes']} min, ID: {prev_out['confirmation_id']}"
    )
    assert _reply_shows_preview(full_reply, prev_out) is True
    assert _reply_shows_preview("Added to your cart.", prev_out) is False

    # 3. Direct defense-in-depth: _update_conv_state_from_turn never arms on unshown preview
    disarmed = _update_conv_state_from_turn(
        {},
        r1["tool_calls"],
        "add D0001",
        "Added to your cart.",
        reply_class="ambiguous",
        prior_pending_conf=None,
        prior_hv_stage="none",
    )
    assert disarmed.get("pending_confirmation_id") is None

    # 4. Cart mutation AFTER preview_order in the same turn clears pending_confirmation_id
    user2, tok2 = _new_user_and_token(base_url, sf, diet="veg", allergens=[], city="Bengaluru")
    httpx2.post(f"{base_url}/api/cart/items", headers={"Authorization": f"Bearer {tok2}"}, json={"dish_id": "D0001", "quantity": 1}, timeout=5.0)
    llm_stale = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "ps1"}]),
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "ps2"}]),
            AIMessage(content="Added another one."),
        ]
    )
    with sf() as db:
        rs = await run_genie_turn(db, user2, message="preview and add one more", bearer_token=tok2, mcp_url=mcp_url, llm=llm_stale)
    assert rs["state"].get("pending_confirmation_id") is None
    assert "**Cart Preview**" not in rs["reply"]


@pytest.mark.anyio
async def test_chat_allergen_connectors_hinglish_and_followup(live_env):
    from app.agent.graph import _extract_chat_allergens, _extract_constraints
    from app.database.models import Dish, Restaurant
    from sqlalchemy import select

    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    # Multi-allergen English connectors
    assert _extract_chat_allergens("I am allergic to peanuts and also shellfish") == ["peanut", "shellfish"]
    assert _extract_chat_allergens("I'm allergic to peanuts, and also shellfish") == ["peanut", "shellfish"]
    assert _extract_chat_allergens("no peanuts, plus shellfish") == ["peanut", "shellfish"]
    assert _extract_chat_allergens("I'm allergic to peanuts as well as shellfish") == ["peanut", "shellfish"]
    assert _extract_chat_allergens("avoid peanuts along with dairy and eggs") == ["dairy", "egg", "peanut"]
    assert _extract_chat_allergens("no peanuts and also no shellfish") == ["peanut", "shellfish"]
    # Positive control: "keep" must NOT become a restriction
    assert _extract_chat_allergens("no peanuts, keep shellfish") == ["peanut"]
    assert _extract_chat_allergens("no peanuts, but shellfish is fine") == ["peanut"]

    # Hinglish / Hindi prefix and suffix negations
    assert _extract_chat_allergens("Peanut nahi chahiye") == ["peanut"]
    assert _extract_chat_allergens("peanuts nahi") == ["peanut"]
    assert _extract_chat_allergens("peanuts nahi chahiye mujhe") == ["peanut"]
    assert _extract_chat_allergens("bina peanut ke") == ["peanut"]
    assert _extract_chat_allergens("peanut mat daalna") == ["peanut"]
    assert _extract_chat_allergens("dairy nahi chahiye, shellfish bhi nahi") == ["dairy", "shellfish"]
    assert _extract_chat_allergens("peanut aur shellfish nahi chahiye") == ["peanut", "shellfish"]
    assert _extract_chat_allergens("mujhe peanut se allergy hai") == ["peanut"]
    assert _extract_chat_allergens("peanut avoid karo") == ["peanut"]

    # Negative controls (no trigger phrase, no allergy question)
    assert _extract_chat_allergens("Peanuts and also shellfish") == []
    assert _extract_chat_allergens("add peanut chikki") == []
    assert _extract_chat_allergens("extra peanuts") == []
    assert _extract_chat_allergens("no problem, go ahead") == []

    # Bare follow-up answer right after Genie asked about allergies
    q_allergy = "Do you have any allergies or dietary restrictions?"
    assert _extract_chat_allergens("Peanuts and also shellfish", prev_ai_message=q_allergy) == ["peanut", "shellfish"]
    assert _extract_chat_allergens("dairy", prev_ai_message=q_allergy) == ["dairy"]
    assert _extract_chat_allergens("None", prev_ai_message=q_allergy) == []
    assert _extract_chat_allergens("No, add peanut chikki", prev_ai_message=q_allergy) == []
    assert _extract_chat_allergens("I love peanuts", prev_ai_message=q_allergy) == []
    # Unrelated question must NOT trigger bare allergen capture
    assert _extract_chat_allergens("Peanuts and also shellfish", prev_ai_message="What would you like to order?") == []

    # Allergen-captured nonveg terms (prawns/shellfish) must NOT unstick veg_only/jain_only
    m1 = _extract_constraints("allergic to peanuts and also prawns", {"veg_only": True, "jain_only": True})
    assert m1["extra_allergens"] == ["peanut", "shellfish"]
    assert m1.get("veg_only") is True
    assert m1.get("jain_only") is True
    m2 = _extract_constraints("prawn nahi chahiye", {"veg_only": True})
    assert m2["extra_allergens"] == ["shellfish"]
    assert m2.get("veg_only") is True
    # Explicit nonveg switch alongside allergen restriction still unsticks veg_only
    m3 = _extract_constraints("allergic to prawns, now chicken for me", {"veg_only": True})
    assert m3["extra_allergens"] == ["shellfish"]
    assert "veg_only" not in m3

    # Live MCP end-to-end: follow-up turn after allergy question blocks BOTH peanut & shellfish dishes
    with sf() as db:
        open_rests = {
            r.id: r.city for r in db.scalars(select(Restaurant).where(Restaurant.is_open.is_(True))).all()
        }
        all_open_dishes = [d for d in db.scalars(select(Dish)).all() if d.restaurant_id in open_rests]
        peanut_by_city = {open_rests[d.restaurant_id]: d for d in all_open_dishes if "peanut" in (d.allergens or [])}
        shellfish_by_city = {open_rests[d.restaurant_id]: d for d in all_open_dishes if "shellfish" in (d.allergens or [])}
        shared_city = next(c for c in shellfish_by_city if c in peanut_by_city)
        peanut_dish = peanut_by_city[shared_city]
        shellfish_dish = shellfish_by_city[shared_city]

    user, tok = _new_user_and_token(base_url, sf, diet="nonveg", allergens=[], city=shared_city)
    llm1 = _ScriptedLLM([AIMessage(content="Do you have any allergies or dietary restrictions?")])
    with sf() as db:
        t1 = await run_genie_turn(db, user, message="hi", bearer_token=tok, mcp_url=mcp_url, llm=llm1)

    llm2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": peanut_dish.id, "quantity": 1}, "id": "ap1"}]),
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": shellfish_dish.id, "quantity": 1}, "id": "ap2"}]),
            AIMessage(content="Both dishes blocked due to your peanut and shellfish allergies."),
        ]
    )
    with sf() as db:
        t2 = await run_genie_turn(
            db, user, message="Peanuts and also shellfish", bearer_token=tok, conversation_id=t1["conversation_id"], mcp_url=mcp_url, llm=llm2
        )
    assert t2["state"]["extra_allergens"] == ["peanut", "shellfish"]
    assert all(tc["is_error"] and tc["output"]["code"] == "ALLERGEN_VIOLATION" for tc in t2["tool_calls"])
    assert t2["cart"]["item_count"] == 0


@pytest.mark.anyio
async def test_max_eta_injected_and_enforced_in_chat_guard(live_env):
    base_url, sf = live_env
    mcp_url = f"{base_url}/mcp"

    user, tok = _new_user_and_token(base_url, sf, diet="veg", allergens=["peanut"], city="Bengaluru")
    # Turn 1: "under 30 mins" -> search_restaurants receives injected max_eta=30,
    # D0001 (ETA 42 min) is blocked with ETA_EXCEEDED, D2114 (ETA 20 min) succeeds!
    llm1 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "search_restaurants", "args": {}, "id": "e1"}]),
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "e2"}]),
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D2114", "quantity": 1}, "id": "e3"}]),
            AIMessage(content="", tool_calls=[{"name": "preview_order", "args": {}, "id": "e4"}]),
            AIMessage(content="Added D2114 (ETA 20 min)."),
        ]
    )
    with sf() as db:
        r1 = await run_genie_turn(
            db, user, message="order something spicy under 300 within 30 mins", bearer_token=tok, mcp_url=mcp_url, llm=llm1
        )
    assert r1["tool_calls"][0]["input"].get("max_eta") == 30
    assert r1["tool_calls"][1]["is_error"] is True
    assert r1["tool_calls"][1]["output"]["code"] == "ETA_EXCEEDED"
    assert r1["tool_calls"][1]["output"]["blocked_by"] == "agent_chat_guard"
    assert r1["tool_calls"][2]["is_error"] is False
    assert r1["cart"]["eta_minutes"] <= 30
    assert r1["state"]["max_eta"] == 30

    # Turn 2: Raising ETA limit to 45 mins allows D0001 (ETA 42 min) after clearing cart
    llm2 = _ScriptedLLM(
        [
            AIMessage(content="", tool_calls=[{"name": "clear_cart", "args": {}, "id": "e5"}]),
            AIMessage(content="", tool_calls=[{"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "e6"}]),
            AIMessage(content="Added D0001 within 45 mins."),
        ]
    )
    with sf() as db:
        r2 = await run_genie_turn(
            db, user, message="actually within 45 mins is fine", bearer_token=tok, conversation_id=r1["conversation_id"], mcp_url=mcp_url, llm=llm2
        )
    assert r2["state"]["max_eta"] == 45
    assert r2["tool_calls"][1]["is_error"] is False
    assert r2["cart"]["eta_minutes"] <= 45
