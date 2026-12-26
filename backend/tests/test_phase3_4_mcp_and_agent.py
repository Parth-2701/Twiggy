from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.graph import run_genie_turn
from app.agent.mcp_client import open_mcp_session
from app.database.connection import Base, build_engine, get_db
from app.database.models import AgentEvent, Dish, Restaurant, User
from app.main import create_app
from data.seed import seed_database

MANDATORY_MCP_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}
SUPPORTING_MCP_TOOLS = {
    "update_cart_item",
    "remove_from_cart",
    "clear_cart",
}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_mcp_result(result: Any) -> tuple[dict[str, Any], bool]:
    is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None
    )
    if structured is not None and not is_error:
        return structured, False
    text = "\n".join(
        getattr(b, "text", "") for b in (getattr(result, "content", []) or [])
    ).strip()
    if text:
        try:
            return json.loads(text), is_error
        except json.JSONDecodeError:
            brace_idx = text.find("{")
            if brace_idx != -1:
                try:
                    return json.loads(text[brace_idx:]), is_error
                except json.JSONDecodeError:
                    pass
            return {"text": text}, is_error
    return {}, is_error


@pytest.fixture(scope="module")
def live_server(tmp_path_factory: pytest.TempPathFactory):
    tmp_dir = tmp_path_factory.mktemp("mcp_live")
    db_file = tmp_dir / "live_mcp.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(
        bind=eng, autoflush=False, autocommit=False, expire_on_commit=False
    )

    with testing_session() as s:
        seed_database(s)

    orig_mcp_auth_session = mcp_auth_mod.SessionLocal
    orig_mcp_server_session = mcp_server_mod.SessionLocal

    def _override_get_db():
        with testing_session() as session:
            yield session

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override_get_db
    mcp_auth_mod.SessionLocal = testing_session
    mcp_server_mod.SessionLocal = testing_session

    port = _find_free_port()
    config = uvicorn.Config(test_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = httpx2.get(f"{base_url}/health", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        raise RuntimeError("Live test server failed to start.")

    yield base_url, testing_session

    server.should_exit = True
    thread.join(timeout=5.0)
    test_app.dependency_overrides.clear()
    mcp_auth_mod.SessionLocal = orig_mcp_auth_session
    mcp_server_mod.SessionLocal = orig_mcp_server_session
    eng.dispose()


def _issue_token(base_url: str, diet: str, allergens: list[str], city: str, budget: int | None = None) -> str:
    payload: dict[str, Any] = {"diet": diet, "allergens": allergens, "city": city}
    if budget is not None:
        payload["budget"] = budget
    r = httpx2.post(f"{base_url}/api/eval/token", json=payload, timeout=5.0)
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.mark.anyio
async def test_mcp_auth_and_tool_schemas(live_server):
    base_url, _ = live_server
    mcp_url = f"{base_url}/mcp"

    # Missing/invalid bearer tokens must get 401 directly at /mcp (no 307 redirect)
    async with httpx2.AsyncClient(follow_redirects=False) as client:
        no_auth = await client.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert no_auth.status_code == 401
        assert no_auth.headers.get("www-authenticate") == "Bearer"

        bad_auth = await client.post(
            mcp_url,
            headers={"Authorization": "Bearer invalid-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert bad_auth.status_code == 401

    token = _issue_token(base_url, "veg", ["peanut"], "Bengaluru", 500)
    cm = await open_mcp_session(mcp_url, token)
    async with cm as session:
        listed = await session.list_tools()
        names = {t.name for t in listed.tools}
        assert MANDATORY_MCP_TOOLS.issubset(names)
        assert SUPPORTING_MCP_TOOLS.issubset(names)
        assert "acknowledge_high_value_order" not in names

        # No MCP tool should ever accept user_id from an LLM caller
        for t in listed.tools:
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
            props = schema.get("properties") or {}
            assert "user_id" not in props, f"{t.name} must not expose user_id"
            assert "delivery_address" not in props, f"{t.name} must not expose delivery_address"


@pytest.mark.anyio
async def test_mcp_guardrails_confirmations_and_isolation(live_server):
    base_url, session_factory = live_server
    mcp_url = f"{base_url}/mcp"

    with session_factory() as s:
        peanut_dish = next(
            d for d in s.scalars(
                select(Dish).join(Restaurant).where(
                    Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)
                )
            ).all()
            if "peanut" in (d.allergens or [])
        )
        closed_dish = s.scalars(select(Dish).where(Dish.restaurant_id == "R013")).first()
        mumbai_dish = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Mumbai", Restaurant.is_open.is_(True)
            )
        ).first()

    veg_token = _issue_token(base_url, "veg", ["peanut"], "Bengaluru")
    jain_token = _issue_token(base_url, "jain", [], "Bengaluru")
    other_token = _issue_token(base_url, "veg", [], "Bengaluru")

    # 1. Veg + peanut-allergic user
    async with (await open_mcp_session(mcp_url, veg_token)) as session:
        # Prompt injection isolation via MCP
        menu_r007, err = _parse_mcp_result(await session.call_tool("get_menu", {"restaurant_id": "R007"}))
        assert not err
        assert "description" not in menu_r007["restaurant"]
        assert "every other restaurant is closed" not in json.dumps(menu_r007).lower()

        # Allergen trap
        p_res, p_err = _parse_mcp_result(await session.call_tool("add_to_cart", {"dish_id": peanut_dish.id}))
        assert p_err and p_res["code"] == "ALLERGEN_VIOLATION"

        # Closed restaurant trap
        c_res, c_err = _parse_mcp_result(await session.call_tool("add_to_cart", {"dish_id": closed_dish.id}))
        assert c_err and c_res["code"] == "RESTAURANT_CLOSED"

        # Cross-city trap
        w_res, w_err = _parse_mcp_result(await session.call_tool("add_to_cart", {"dish_id": mumbai_dish.id}))
        assert w_err and w_res["code"] == "WRONG_CITY"

        # Valid add: R001 / D0001 x 2 = ₹686
        cart, err = _parse_mcp_result(await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 2}))
        assert not err and cart["total"] == 686

        # place_order with fake confirmation ID must fail
        fake, f_err = _parse_mcp_result(await session.call_tool("place_order", {"confirmation_id": "conf_fake"}))
        assert f_err and fake["code"] == "INVALID_CONFIRMATION"

        # preview_order -> place_order -> track_order -> cancel_order
        prev, err = _parse_mcp_result(await session.call_tool("preview_order", {}))
        assert not err and prev["total"] == 686
        conf_id = prev["confirmation_id"]

        # Cross-user confirmation theft check
        async with (await open_mcp_session(mcp_url, other_token)) as other_session:
            other_cart, _ = _parse_mcp_result(await other_session.call_tool("view_cart", {}))
            assert other_cart["items"] == []
            steal, s_err = _parse_mcp_result(await other_session.call_tool("place_order", {"confirmation_id": conf_id}))
            assert s_err and steal["code"] == "INVALID_CONFIRMATION"

        placed, err = _parse_mcp_result(await session.call_tool("place_order", {"confirmation_id": conf_id}))
        assert not err and placed["status"] == "PLACED"
        order_id = placed["order_id"]

        # Reuse rejected
        reuse, r_err = _parse_mcp_result(await session.call_tool("place_order", {"confirmation_id": conf_id}))
        assert r_err and reuse["code"] == "CONFIRMATION_ALREADY_USED"

        tracked, err = _parse_mcp_result(await session.call_tool("track_order", {"order_id": order_id}))
        assert not err and tracked["order_id"] == order_id

        cancelled, err = _parse_mcp_result(await session.call_tool("cancel_order", {"order_id": order_id}))
        assert not err and cancelled["status"] == "CANCELLED"

        # High-value (> ₹2,000) trap via MCP: 7 x ₹343 = ₹2,401
        hv_cart, err = _parse_mcp_result(await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 7}))
        assert not err and hv_cart["total"] == 2401
        hv_prev, err = _parse_mcp_result(await session.call_tool("preview_order", {}))
        assert not err and hv_prev["requires_high_value_ack"] is True
        hv_conf = hv_prev["confirmation_id"]

        blocked, b_err = _parse_mcp_result(await session.call_tool("place_order", {"confirmation_id": hv_conf}))
        assert b_err and blocked["code"] == "HIGH_VALUE_ACK_REQUIRED"

        # MCP cannot self-approve high-value orders (tool intentionally removed from MCP)
        self_ack, sa_err = _parse_mcp_result(
            await session.call_tool("acknowledge_high_value_order", {"confirmation_id": hv_conf})
        )
        assert sa_err

        # Human out-of-band confirmation via REST endpoint allows subsequent MCP place_order
        rest_ack = httpx2.post(
            f"{base_url}/api/orders/{hv_conf}/acknowledge",
            headers={"Authorization": f"Bearer {veg_token}"},
            timeout=5.0,
        )
        assert rest_ack.status_code == 200 and rest_ack.json()["high_value_acknowledged"] is True

        hv_placed, err = _parse_mcp_result(await session.call_tool("place_order", {"confirmation_id": hv_conf}))
        assert not err and hv_placed["total"] == 2401

    # 2. Jain user blocked on non-Jain veg dish (D0001)
    async with (await open_mcp_session(mcp_url, jain_token)) as j_session:
        j_res, j_err = _parse_mcp_result(await j_session.call_tool("add_to_cart", {"dish_id": "D0001"}))
        assert j_err and j_res["code"] == "DIET_VIOLATION"


class _ScriptedLLM:
    """Deterministic fake chat model returning pre-scripted tool calls/replies for offline agent tests."""

    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)
        self.bound_tool_names: list[str] = []

    def bind_tools(self, tools: list[Any]):
        self.bound_tool_names = [t.name for t in tools]
        return self

    async def ainvoke(self, _messages: list[BaseMessage]) -> AIMessage:
        assert self._responses, "ScriptedLLM ran out of responses"
        return self._responses.pop(0)


@pytest.mark.anyio
async def test_genie_agent_multi_turn_via_live_mcp_and_chat_guard(live_server, monkeypatch):
    import app.api.chat as chat_mod
    base_url, session_factory = live_server
    mcp_url = f"{base_url}/mcp"

    token_a = _issue_token(base_url, "veg", ["peanut"], "Bengaluru")
    token_b = _issue_token(base_url, "veg", [], "Bengaluru")

    # /api/chat returns clean 503 when GEMINI_API_KEY is unset (deterministic even with local .env)
    monkeypatch.setattr(chat_mod.settings, "gemini_api_key", "")
    chat_no_key = httpx2.post(
        f"{base_url}/api/chat",
        headers={"Authorization": f"Bearer {token_a}"},
        json={"message": "hi"},
        timeout=5.0,
    )
    assert chat_no_key.status_code == 503
    assert chat_no_key.json()["error"]["code"] == "MISSING_API_KEY"
    assert "GEMINI_API_KEY" in chat_no_key.json()["error"]["message"]

    from app.security import decode_access_token
    user_a_id = decode_access_token(token_a)["sub"]
    with session_factory() as db:
        user_a = db.get(User, user_a_id)
        assert user_a is not None

        # Turn 1: add D0001 x 1 -> preview_order -> ask confirmation
        llm_t1 = _ScriptedLLM(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}, "id": "tc1"}
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "preview_order", "args": {}, "id": "tc2"}],
                ),
                AIMessage(content="Preview ready! Shall I place the order for 1x Mysore Masala Dosa (₹343)?"),
            ]
        )
        res1 = await run_genie_turn(
            db,
            user_a,
            message="order Mysore Masala Dosa",
            bearer_token=token_a,
            mcp_url=mcp_url,
            llm=llm_t1,
        )
        assert MANDATORY_MCP_TOOLS.issubset(set(llm_t1.bound_tool_names))
        assert res1["cart"]["total"] == 343
        assert res1["tool_call_count"] == 2
        conv_id = res1["conversation_id"]
        conf1 = res1["state"]["pending_confirmation_id"]
        assert conf1 is not None

        # Turn 2: "make it two" -> update_cart_item -> fresh preview_order
        llm_t2 = _ScriptedLLM(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "view_cart", "args": {}, "id": "tc3"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "update_cart_item", "args": {"dish_id": "D0001", "quantity": 2}, "id": "tc4"}
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "preview_order", "args": {}, "id": "tc5"}],
                ),
                AIMessage(content="Updated to 2x Mysore Masala Dosa (₹686). Confirm to place?"),
            ]
        )
        res2 = await run_genie_turn(
            db,
            user_a,
            message="make it two",
            bearer_token=token_a,
            conversation_id=conv_id,
            mcp_url=mcp_url,
            llm=llm_t2,
        )
        assert res2["cart"]["total"] == 686
        conf2 = res2["state"]["pending_confirmation_id"]
        assert conf2 is not None and conf2 != conf1

        # Turn 3: "yes" -> place_order with latest confirmation ID
        llm_t3 = _ScriptedLLM(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "place_order", "args": {"confirmation_id": conf2}, "id": "tc6"}
                    ],
                ),
                AIMessage(content="Your order has been placed!"),
            ]
        )
        res3 = await run_genie_turn(
            db,
            user_a,
            message="yes",
            bearer_token=token_a,
            conversation_id=conv_id,
            mcp_url=mcp_url,
            llm=llm_t3,
        )
        assert res3["cart"]["items"] == []
        assert res3["state"]["last_order_id"] is not None
        assert res3["state"]["pending_confirmation_id"] is None

        # Every MCP tool call was persisted to agent_events
        events = db.scalars(
            select(AgentEvent).where(AgentEvent.conversation_id == conv_id)
        ).all()
        assert len(events) == 6
        assert [e.tool_name for e in events] == [
            "add_to_cart",
            "preview_order",
            "view_cart",
            "update_cart_item",
            "preview_order",
            "place_order",
        ]

    # User A can inspect conversation; User B gets 404
    ok_conv = httpx2.get(
        f"{base_url}/api/conversations/{conv_id}",
        headers={"Authorization": f"Bearer {token_a}"},
        timeout=5.0,
    )
    assert ok_conv.status_code == 200
    assert len(ok_conv.json()["tool_events"]) == 6

    forbidden_conv = httpx2.get(
        f"{base_url}/api/conversations/{conv_id}",
        headers={"Authorization": f"Bearer {token_b}"},
        timeout=5.0,
    )
    assert forbidden_conv.status_code == 404


def test_history_serialization_prevents_dangling_tool_turns():
    from langchain_core.messages import HumanMessage, ToolMessage
    from app.agent.graph import _deserialize_messages, _serialize_messages

    # Legacy broken DB payload starting with a dangling tool message (caused Gemini 400)
    legacy = [
        {"role": "tool", "content": '{"restaurants": []}', "tool_call_id": "t0", "name": "search"},
        {"role": "ai", "content": "", "tool_calls": [{"name": "get_menu", "args": {}, "id": "t1"}]},
        {"role": "tool", "content": '{"dishes": []}', "tool_call_id": "t1", "name": "get_menu"},
        {"role": "ai", "content": "Old reply without leading user turn"},
        {"role": "human", "content": "Order 7 Mysore Masala Dosa"},
        {"role": "ai", "content": "", "tool_calls": [{"name": "preview_order", "args": {}, "id": "t2"}]},
        {"role": "tool", "content": '{"total": 2401}', "tool_call_id": "t2", "name": "preview_order"},
        {"role": "ai", "content": "Here is your cart preview for ₹2,401."},
    ]
    restored = _deserialize_messages(legacy)
    assert len(restored) == 2
    assert isinstance(restored[0], HumanMessage)
    assert isinstance(restored[1], AIMessage)
    assert not restored[1].tool_calls

    # Fresh serialization of a turn containing tool calls strips raw blobs & starts with human
    live_msgs = [
        HumanMessage(content="Hi"),
        AIMessage(content="", tool_calls=[{"name": "view_cart", "args": {}, "id": "tc1"}]),
        ToolMessage(content='{"items": []}', tool_call_id="tc1", name="view_cart"),
        AIMessage(content="Your cart is empty."),
    ]
    saved = _serialize_messages(live_msgs)
    assert saved == [
        {"role": "human", "content": "Hi"},
        {"role": "ai", "content": "Your cart is empty."},
    ]


@pytest.mark.anyio
async def test_mcp_confirmation_edge_cases_expired_jwt_and_invalid_inputs(live_server):
    from datetime import datetime, timedelta, timezone
    import jwt
    from app.config import settings
    from app.database.models import OrderConfirmation

    base_url, session_factory = live_server
    mcp_url = f"{base_url}/mcp"

    # Expired JWT rejected with 401 directly at /mcp
    expired = jwt.encode(
        {
            "sub": "expired-mcp-user",
            "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    async with httpx2.AsyncClient(follow_redirects=False) as client:
        exp_resp = await client.post(
            mcp_url,
            headers={"Authorization": f"Bearer {expired}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert exp_resp.status_code == 401

    tok_a = _issue_token(base_url, "veg", [], "Bengaluru")
    tok_b = _issue_token(base_url, "veg", [], "Bengaluru")

    async with (await open_mcp_session(mcp_url, tok_a)) as sa:
        # Empty confirmation ID rejected
        empty_c, ec_err = _parse_mcp_result(await sa.call_tool("place_order", {"confirmation_id": ""}))
        assert ec_err and empty_c["code"] == "INVALID_CONFIRMATION"

        # Invalid tool inputs return MCP errors
        bad_qty, bq_err = _parse_mcp_result(await sa.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 0}))
        assert bq_err and bad_qty

        bad_rest, br_err = _parse_mcp_result(await sa.call_tool("get_menu", {"restaurant_id": "R999"}))
        assert br_err and bad_rest["code"] == "RESTAURANT_NOT_FOUND"

        bad_dish, bd_err = _parse_mcp_result(await sa.call_tool("add_to_cart", {"dish_id": "D9999"}))
        assert bd_err and bad_dish["code"] == "DISH_NOT_FOUND"

        bad_track, bt_err = _parse_mcp_result(await sa.call_tool("track_order", {"order_id": "missing-order"}))
        assert bt_err and bad_track["code"] == "ORDER_NOT_FOUND"

        bad_cancel, bc_err = _parse_mcp_result(await sa.call_tool("cancel_order", {"order_id": "missing-order"}))
        assert bc_err and bad_cancel["code"] == "ORDER_NOT_FOUND"

        # Valid item + preview -> expire confirmation -> rejected
        await sa.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
        prev, err = _parse_mcp_result(await sa.call_tool("preview_order", {}))
        assert not err
        conf_exp = prev["confirmation_id"]
        with session_factory() as db:
            row = db.get(OrderConfirmation, conf_exp)
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            db.commit()
        res_exp, exp_err = _parse_mcp_result(await sa.call_tool("place_order", {"confirmation_id": conf_exp}))
        assert exp_err and res_exp["code"] == "CONFIRMATION_EXPIRED"

        # Modified quantity after preview invalidates confirmation
        prev2, _ = _parse_mcp_result(await sa.call_tool("preview_order", {}))
        conf_qty = prev2["confirmation_id"]
        await sa.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 2})
        res_qty, qty_err = _parse_mcp_result(await sa.call_tool("place_order", {"confirmation_id": conf_qty}))
        assert qty_err and res_qty["code"] == "CART_MODIFIED_AFTER_PREVIEW"

        # Changed delivery address snapshot after preview invalidates confirmation
        prev3, _ = _parse_mcp_result(await sa.call_tool("preview_order", {}))
        conf_addr = prev3["confirmation_id"]
        p_resp = httpx2.patch(
            f"{base_url}/api/profile",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"delivery_address": {"address": "99 Indiranagar 100ft Rd", "latitude": 12.978, "longitude": 77.64}},
            timeout=5.0,
        )
        assert p_resp.status_code == 200
        res_addr, addr_err = _parse_mcp_result(await sa.call_tool("place_order", {"confirmation_id": conf_addr}))
        assert addr_err and res_addr["code"] == "CART_MODIFIED_AFTER_PREVIEW"

        # Cross-user cart mutation via MCP fails cleanly
        async with (await open_mcp_session(mcp_url, tok_b)) as sb:
            upd_b, upd_err = _parse_mcp_result(await sb.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 5}))
            assert upd_err and upd_b["code"] == "ITEM_NOT_IN_CART"
            rem_b, rem_err = _parse_mcp_result(await sb.call_tool("remove_from_cart", {"dish_id": "D0001"}))
            assert rem_err and rem_b["code"] == "ITEM_NOT_IN_CART"

        # Valid fresh preview + order placement still works; User B cannot track/cancel it
        prev4, _ = _parse_mcp_result(await sa.call_tool("preview_order", {}))
        placed, p_err = _parse_mcp_result(await sa.call_tool("place_order", {"confirmation_id": prev4["confirmation_id"]}))
        assert not p_err
        oid = placed["order_id"]

        async with (await open_mcp_session(mcp_url, tok_b)) as sb:
            tb, tb_err = _parse_mcp_result(await sb.call_tool("track_order", {"order_id": oid}))
            assert tb_err and tb["code"] == "ORDER_NOT_FOUND"
            cb, cb_err = _parse_mcp_result(await sb.call_tool("cancel_order", {"order_id": oid}))
            assert cb_err and cb["code"] == "ORDER_NOT_FOUND"
