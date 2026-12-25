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
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.mcp_client import open_mcp_session
from app.database.connection import Base, build_engine, get_db
from app.database.models import Dish, Restaurant
from app.main import create_app
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_mcp(result: Any) -> tuple[dict[str, Any], bool]:
    is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None
    )
    if structured is not None and not is_error:
        return structured, False
    text = "\n".join(getattr(b, "text", "") for b in (getattr(result, "content", []) or [])).strip()
    return (json.loads(text) if text else {}), is_error


@pytest.fixture()
def pref_env(tmp_path: Path):
    db_file = tmp_path / "phase6_prefs.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as s:
        seed_database(s)

    def _override():
        with sf() as s:
            yield s

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override
    with TestClient(test_app) as client:
        yield client, sf
    test_app.dependency_overrides.clear()
    eng.dispose()


def _eval_headers(client: TestClient, diet: str, allergens: list[str], city: str):
    r = client.post("/api/eval/token", json={"diet": diet, "allergens": allergens, "city": city})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _place(client: TestClient, headers: dict[str, str], dish_id: str, qty: int = 1) -> str:
    assert client.post("/api/cart/items", headers=headers, json={"dish_id": dish_id, "quantity": qty}).status_code == 200
    conf = client.post("/api/orders/preview", headers=headers).json()["confirmation_id"]
    resp = client.post("/api/orders", headers=headers, json={"confirmation_id": conf})
    assert resp.status_code == 201
    return resp.json()["order_id"]


def test_preferences_first_time_repeated_cancelled_isolation_and_revalidation(pref_env):
    client, sf = pref_env
    user_a = _eval_headers(client, "veg", [], "Bengaluru")
    user_b = _eval_headers(client, "veg", [], "Bengaluru")

    # 1. First-time user has no fabricated preferences
    empty = client.get("/api/orders/preferences", headers=user_a).json()
    assert empty["has_history"] is False
    assert empty["completed_order_count"] == 0
    assert empty["favorite_dishes"] == []
    assert empty["favorite_restaurants"] == []

    # Find a dairy veg dish in Bengaluru (separate restaurant from R001)
    with sf() as s:
        dairy_dish = next(
            d for d in s.scalars(
                select(Dish).join(Restaurant).where(
                    Restaurant.city == "Bengaluru",
                    Restaurant.is_open.is_(True),
                    Restaurant.id != "R001",
                    Dish.veg_type == "veg",
                )
            ).all()
            if "dairy" in (d.allergens or [])
        )

    # 2. Repeated orders at R001 (D0001 x2 orders), 1 order at second restaurant, 1 CANCELLED order
    _place(client, user_a, "D0001", 1)
    _place(client, user_a, "D0001", 2)
    _place(client, user_a, dairy_dish.id, 1)
    cancelled_id = _place(client, user_a, "D0003", 1)
    assert client.post(f"/api/orders/{cancelled_id}/cancel", headers=user_a).status_code == 200

    # 3. Cancelled order (D0003) MUST be excluded; D0001 ranked #1
    prefs = client.get("/api/orders/preferences", headers=user_a).json()
    assert prefs["has_history"] is True
    assert prefs["completed_order_count"] == 3
    dish_ids = [d["dish_id"] for d in prefs["favorite_dishes"]]
    assert "D0003" not in dish_ids
    assert dish_ids[0] == "D0001"
    assert prefs["favorite_dishes"][0]["order_count"] == 2
    assert prefs["favorite_dishes"][0]["total_quantity"] == 3
    assert prefs["favorite_restaurants"][0]["restaurant_id"] == "R001"
    assert prefs["favorite_restaurants"][0]["order_count"] == 2
    assert len(prefs["favorite_restaurants"]) == 2
    assert prefs["avg_spice_level"] is not None

    # Restaurant filter ("Chaat Hub") returns only R001 history
    filtered = client.get("/api/orders/preferences?restaurant_query=Chaat%20Hub", headers=user_a).json()
    assert filtered["completed_order_count"] == 2
    assert all(r["restaurant_id"] == "R001" for r in filtered["favorite_restaurants"])

    # Unmatched restaurant filter returns honest empty result
    miss = client.get("/api/orders/preferences?restaurant_query=Meghana", headers=user_a).json()
    assert miss["has_history"] is False
    assert "Meghana" in miss["message"]

    # 4. Strict user isolation: User B sees zero of User A's history
    prefs_b = client.get("/api/orders/preferences", headers=user_b).json()
    assert prefs_b["has_history"] is False
    assert prefs_b["completed_order_count"] == 0

    # 5. Live revalidation: update User A to jain + dairy allergy -> D0001 (non-jain) & dairy_dish flagged NOT orderable!
    assert client.patch("/api/profile", headers=user_a, json={"diet": "jain", "allergens": ["dairy"]}).status_code == 200
    reval = client.get("/api/orders/preferences", headers=user_a).json()
    by_id = {d["dish_id"]: d for d in reval["favorite_dishes"]}
    assert by_id["D0001"]["is_currently_orderable"] is False
    assert any("Jain" in r for r in by_id["D0001"]["unavailable_reasons"])
    assert by_id[dairy_dish.id]["is_currently_orderable"] is False
    assert any("dairy" in r.lower() for r in by_id[dairy_dish.id]["unavailable_reasons"])

    # 6. Restaurant closed after past order -> flagged NOT orderable
    with sf() as s:
        r001 = s.get(Restaurant, "R001")
        r001.is_open = False
        s.commit()
    closed_check = client.get("/api/orders/preferences?restaurant_query=R001", headers=user_a).json()
    assert closed_check["favorite_dishes"][0]["is_currently_orderable"] is False
    assert any("closed" in r.lower() for r in closed_check["favorite_dishes"][0]["unavailable_reasons"])


@pytest.mark.anyio
async def test_mcp_get_past_preferences_tool(tmp_path: Path):
    db_file = tmp_path / "phase6_mcp_prefs.db"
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
    mcp_url = f"{base_url}/mcp"

    try:
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                if httpx2.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        tok = httpx2.post(
            f"{base_url}/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
            timeout=5.0,
        ).json()["token"]

        async with (await open_mcp_session(mcp_url, tok)) as s:
            names = {t.name for t in (await s.list_tools()).tools}
            assert "get_past_preferences" in names

            # Empty first
            p0, err0 = _parse_mcp(await s.call_tool("get_past_preferences", {}))
            assert not err0 and p0["has_history"] is False

            # Place order via MCP -> preference recall picks it up (does NOT auto-order)
            await s.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
            prev, _ = _parse_mcp(await s.call_tool("preview_order", {}))
            await s.call_tool("place_order", {"confirmation_id": prev["confirmation_id"]})

            p1, err1 = _parse_mcp(await s.call_tool("get_past_preferences", {"restaurant_query": "R001"}))
            assert not err1 and p1["has_history"] is True
            assert p1["favorite_dishes"][0]["dish_id"] == "D0001"
            assert p1["favorite_dishes"][0]["is_currently_orderable"] is True
            # Cart remains empty (no auto-order!)
            cart_now, _ = _parse_mcp(await s.call_tool("view_cart", {}))
            assert cart_now["item_count"] == 0
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        test_app.dependency_overrides.clear()
        mcp_auth_mod.SessionLocal = orig_auth
        mcp_server_mod.SessionLocal = orig_srv
        eng.dispose()
