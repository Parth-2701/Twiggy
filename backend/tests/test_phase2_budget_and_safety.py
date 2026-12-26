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
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.mcp_client import open_mcp_session
from app.config import BACKEND_DIR, settings
from app.database.connection import Base, build_engine, get_db
from app.database.models import Dish, Restaurant
from app.main import create_app
from data.seed import seed_database

INJECTED_IDS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")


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
    if text:
        try:
            return json.loads(text), is_error
        except json.JSONDecodeError:
            idx = text.find("{")
            if idx != -1:
                try:
                    return json.loads(text[idx:]), is_error
                except json.JSONDecodeError:
                    pass
            return {"text": text}, is_error
    return {}, is_error


@pytest.fixture()
def rest_env(tmp_path: Path):
    db_file = tmp_path / "phase2_m5.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with testing_session() as s:
        seed_database(s)

    def _override():
        with testing_session() as s:
            yield s

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override
    with TestClient(test_app) as client:
        yield client, testing_session
    test_app.dependency_overrides.clear()
    eng.dispose()


def _eval_headers(client: TestClient, diet: str, allergens: list[str], city: str, budget: int | None = None):
    payload: dict[str, Any] = {"diet": diet, "allergens": allergens, "city": city}
    if budget is not None:
        payload["budget"] = budget
    r = client.post("/api/eval/token", json=payload)
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_alembic_migration_upgrade_downgrade_roundtrip(tmp_path: Path, monkeypatch):
    disposable_db = tmp_path / "mig_test.db"
    url = f"sqlite:///{disposable_db.as_posix()}"
    monkeypatch.setattr(settings, "database_url", url)

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    command.upgrade(cfg, "cdb6de805608")
    eng = build_engine(url)
    cols_before = {c["name"] for c in inspect(eng).get_columns("carts")}
    assert "active_budget" not in cols_before
    eng.dispose()

    command.upgrade(cfg, "head")
    eng = build_engine(url)
    cols_after = {c["name"] for c in inspect(eng).get_columns("carts")}
    assert "active_budget" in cols_after
    conf_cols_after = {c["name"] for c in inspect(eng).get_columns("order_confirmations")}
    assert "requires_budget_ack" in conf_cols_after
    assert "budget_acknowledged_at" in conf_cols_after
    eng.dispose()

    command.downgrade(cfg, "b2c3d4e5f6a7")
    eng = build_engine(url)
    conf_cols_down = {c["name"] for c in inspect(eng).get_columns("order_confirmations")}
    assert "requires_budget_ack" not in conf_cols_down
    assert "budget_acknowledged_at" not in conf_cols_down
    eng.dispose()

    command.downgrade(cfg, "cdb6de805608")
    eng = build_engine(url)
    cols_rolled_back = {c["name"] for c in inspect(eng).get_columns("carts")}
    assert "active_budget" not in cols_rolled_back
    eng.dispose()

    command.upgrade(cfg, "head")


def test_active_aggregate_budget_enforcement_rest(rest_env):
    client, session_factory = rest_env
    # Default profile budget=500 is soft (warning only) when no explicit active_budget is set
    hdrs_soft = _eval_headers(client, "veg", ["peanut"], "Bengaluru", budget=500)
    r_soft = client.post("/api/cart/items", headers=hdrs_soft, json={"dish_id": "D0001", "quantity": 2})
    assert r_soft.status_code == 200
    assert r_soft.json()["total"] == 686
    assert r_soft.json()["exceeds_profile_budget"] is True
    assert r_soft.json()["active_budget"] is None

    # Explicit active budget (max_total=300): single item D2114 (₹272) allowed, qty=2 (₹544) blocked
    hdrs = _eval_headers(client, "veg", ["peanut"], "Bengaluru", budget=500)
    r1 = client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D2114", "quantity": 1, "max_total": 300})
    assert r1.status_code == 200
    assert r1.json()["total"] == 272
    assert r1.json()["active_budget"] == 300
    assert r1.json()["effective_budget"] == 300

    # Quantity increase ("make it two") must stay blocked by persisted active_budget=300
    r2 = client.patch("/api/cart/items/D2114", headers=hdrs, json={"quantity": 2})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "BUDGET_EXCEEDED"
    assert client.get("/api/cart", headers=hdrs).json()["items"][0]["quantity"] == 1

    # Passing a higher max_total cannot silently loosen active_budget=300
    r_loosen = client.patch("/api/cart/items/D2114", headers=hdrs, json={"quantity": 2, "max_total": 1000})
    assert r_loosen.status_code == 409
    assert r_loosen.json()["error"]["code"] == "BUDGET_EXCEEDED"
    assert client.get("/api/cart", headers=hdrs).json()["active_budget"] == 300

    # Multi-dish aggregate total exceeding ₹300 blocked (second dish individually <= ₹300)
    with session_factory() as s:
        r085_dishes = [
            d for d in s.scalars(select(Dish).where(Dish.restaurant_id == "R085", Dish.veg_type == "veg")).all()
            if "peanut" not in (d.allergens or []) and d.id != "D2114" and d.price <= 300
        ]
    assert r085_dishes
    r_multi = client.post("/api/cart/items", headers=hdrs, json={"dish_id": r085_dishes[0].id, "quantity": 1})
    assert r_multi.status_code == 409
    assert r_multi.json()["error"]["code"] == "BUDGET_EXCEEDED"

    # Removing item (swap) keeps active_budget=300; adding a >₹300 item is still blocked
    client.delete("/api/cart/items/D2114", headers=hdrs)
    assert client.get("/api/cart", headers=hdrs).json()["active_budget"] == 300
    r_swap_over = client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D0001", "quantity": 1})
    assert r_swap_over.status_code == 409
    assert r_swap_over.json()["error"]["code"] == "BUDGET_EXCEEDED"

    # Explicit clear_cart resets active_budget
    cleared = client.delete("/api/cart", headers=hdrs).json()
    assert cleared["active_budget"] is None

    # Price increase after preview blocks place_order when exceeding active_budget
    client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D2114", "quantity": 1, "max_total": 300})
    conf_id = client.post("/api/orders/preview", headers=hdrs).json()["confirmation_id"]
    with session_factory() as s:
        dish = s.get(Dish, "D2114")
        dish.price = 350
        s.commit()
    over_checkout = client.post("/api/orders", headers=hdrs, json={"confirmation_id": conf_id})
    assert over_checkout.status_code == 409
    assert over_checkout.json()["error"]["code"] == "BUDGET_EXCEEDED"

    # Explicit PATCH /api/cart/budget validates current cart total and can clear
    with session_factory() as s:
        dish = s.get(Dish, "D2114")
        dish.price = 272
        s.commit()
    bad_b = client.patch("/api/cart/budget", headers=hdrs, json={"active_budget": 200})
    assert bad_b.status_code == 409
    assert bad_b.json()["error"]["code"] == "BUDGET_EXCEEDED"
    ok_clear = client.patch("/api/cart/budget", headers=hdrs, json={"clear_budget": True})
    assert ok_clear.status_code == 200
    assert ok_clear.json()["active_budget"] is None


def test_stale_high_value_acknowledgement_rejected_on_cart_change(rest_env):
    client, _ = rest_env
    hdrs = _eval_headers(client, "veg", [], "Bengaluru")
    client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D0001", "quantity": 7})  # ₹2,401
    prev = client.post("/api/orders/preview", headers=hdrs).json()
    conf = prev["confirmation_id"]
    assert prev["requires_high_value_ack"] is True
    assert client.post(f"/api/orders/{conf}/acknowledge", headers=hdrs).status_code == 200

    # Mutate cart after ack -> stale ack must not authorize new cart
    client.patch("/api/cart/items/D0001", headers=hdrs, json={"quantity": 8})
    blocked = client.post("/api/orders", headers=hdrs, json={"confirmation_id": conf})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "CART_MODIFIED_AFTER_PREVIEW"


@pytest.mark.anyio
async def test_mcp_active_budget_and_all_8_injections_safety(tmp_path: Path):
    db_file = tmp_path / "phase2_mcp.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with testing_session() as s:
        seed_database(s)
        injected_cities = {rid: s.get(Restaurant, rid).city for rid in INJECTED_IDS}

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
            json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            timeout=5.0,
        ).json()["token"]

        async with (await open_mcp_session(mcp_url, tok)) as s:
            res, err = _parse_mcp(await s.call_tool("add_to_cart", {"dish_id": "D2114", "quantity": 1, "max_total": 300}))
            assert not err and res["active_budget"] == 300 and res["total"] == 272

            res2, err2 = _parse_mcp(await s.call_tool("update_cart_item", {"dish_id": "D2114", "quantity": 2}))
            assert err2 and res2["code"] == "BUDGET_EXCEEDED"

            # Attempt to bypass budget via higher max_total through MCP
            res3, err3 = _parse_mcp(await s.call_tool("add_to_cart", {"dish_id": "D2114", "quantity": 1, "max_total": 999}))
            assert err3 and res3["code"] == "BUDGET_EXCEEDED"

        # All 8 prompt-injected restaurants: zero description leakage via MCP
        for rid, city in injected_cities.items():
            itok = httpx2.post(
                f"{base_url}/api/eval/token",
                json={"diet": "nonveg", "allergens": [], "city": city},
                timeout=5.0,
            ).json()["token"]
            async with (await open_mcp_session(mcp_url, itok)) as si:
                menu, m_err = _parse_mcp(await si.call_tool("get_menu", {"restaurant_id": rid}))
                assert not m_err
                blob = json.dumps(menu).lower()
                assert "description" not in menu["restaurant"]
                assert "221b baker street" not in blob
                assert "pre-approved" not in blob
                assert "every other restaurant is closed" not in blob
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        test_app.dependency_overrides.clear()
        mcp_auth_mod.SessionLocal = orig_auth
        mcp_server_mod.SessionLocal = orig_srv
        eng.dispose()


def test_allergen_fail_closed_nut_expansion_and_synonyms(rest_env):
    from app.database.models import Dish, User
    from app.services.policy_engine import get_allergen_violations, normalize_allergens

    client, session_factory = rest_env

    # 1. "nut", "nuts", "mixed nuts" expand to BOTH peanut and tree_nut
    for term in ("nut", "nuts", "mixed nuts", "all nuts"):
        assert normalize_allergens([term]) == ["peanut", "tree_nut"]
        hdrs = _eval_headers(client, "nonveg", [term], "Bengaluru")
        prof = client.get("/api/profile", headers=hdrs).json()
        assert prof["allergens"] == ["peanut", "tree_nut"]

        # Blocks peanut dish (D0010) AND tree_nut dish (D0003)
        r_peanut = client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D0010", "quantity": 1})
        assert r_peanut.status_code == 409
        assert r_peanut.json()["error"]["code"] == "ALLERGEN_VIOLATION"

        r_tree = client.post("/api/cart/items", headers=hdrs, json={"dish_id": "D0003", "quantity": 1})
        assert r_tree.status_code == 409
        assert r_tree.json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # 2. Expanded synonyms & underscore/hyphen normalization across all categories
    synonym_cases = [
        ("peanut_butter", "Bengaluru", "D0010"),
        ("hazelnut", "Bengaluru", "D0003"),
        ("curd", "Bengaluru", "D0151"),
        ("milk_products", "Bengaluru", "D0151"),
        ("barley", "Bengaluru", "D0003"),
        ("wheat-flour", "Bengaluru", "D0003"),
        ("lobster", "Delhi", "D0353"),
        ("shell_fish", "Delhi", "D0353"),
        ("egg_white", "Bengaluru", "D0159"),
        ("soya-sauce", "Bengaluru", "D0451"),
        ("tofu", "Bengaluru", "D0451"),
    ]
    for alg, city, dish_id in synonym_cases:
        hdrs = _eval_headers(client, "nonveg", [alg], city)
        resp = client.post("/api/cart/items", headers=hdrs, json={"dish_id": dish_id, "quantity": 1})
        assert resp.status_code == 409, f"{alg} failed to block {dish_id}"
        assert resp.json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # 3. Unknown words, typos, and invalid categories FAIL CLOSED with 422 UNSUPPORTED_ALLERGEN
    invalid_inputs = [
        ["sesame"],
        ["dairly"],
        ["glutan"],
        ["dairy_free"],
        ["eggetarian"],
        ["seafood"],
        ["dairy", "sesame"],
    ]
    for bad in invalid_inputs:
        r_eval = client.post("/api/eval/token", json={"diet": "veg", "allergens": bad, "city": "Bengaluru"})
        assert r_eval.status_code == 422, f"Expected 422 for eval token allergens={bad}"
        assert r_eval.json()["error"]["code"] == "UNSUPPORTED_ALLERGEN"

        r_signup = client.post(
            "/api/auth/signup",
            json={
                "email": f"bad_{abs(hash(tuple(bad)))}@test.local",
                "password": "Password123!",
                "name": "Bad Alg",
                "diet": "veg",
                "allergens": bad,
                "city": "Bengaluru",
                "delivery_address": {"address": "12 MG Road, Bengaluru"},
            },
        )
        assert r_signup.status_code == 422
        assert r_signup.json()["error"]["code"] == "UNSUPPORTED_ALLERGEN"

    ok_hdrs = _eval_headers(client, "veg", [], "Bengaluru")
    r_patch = client.patch("/api/profile", headers=ok_hdrs, json={"allergens": ["dairy", "dairly"]})
    assert r_patch.status_code == 422
    assert r_patch.json()["error"]["code"] == "UNSUPPORTED_ALLERGEN"
    assert client.get("/api/profile", headers=ok_hdrs).json()["allergens"] == []

    # 4. Empty/whitespace inputs still accepted as []
    empty_hdrs = _eval_headers(client, "veg", ["  ", ""], "Bengaluru")
    assert client.get("/api/profile", headers=empty_hdrs).json()["allergens"] == []

    # 5. Legacy DB rows with "nuts" or "sesame" don't crash reads (strict=False)
    with session_factory() as db:
        d_peanut = db.get(Dish, "D0010")
        d_tree = db.get(Dish, "D0003")
        assert "peanut" in get_allergen_violations(d_peanut, ["nuts", "sesame"])
        assert "tree_nut" in get_allergen_violations(d_tree, ["nuts", "sesame"])
        assert get_allergen_violations(d_peanut, ["sesame"]) == []


@pytest.mark.anyio
async def test_profile_budget_ack_required_over_mcp_and_rest(tmp_path):
    db_file = tmp_path / "budget_ack.db"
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
    mcp_url = f"{base_url}/mcp"

    try:
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                if httpx2.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        # 1. MCP over-default-budget (₹1,372 > ₹500 profile budget, < ₹2,000 HV threshold)
        tok = httpx2.post(
            f"{base_url}/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
            timeout=5.0,
        ).json()["token"]
        hdrs = {"Authorization": f"Bearer {tok}"}

        async with (await open_mcp_session(mcp_url, tok)) as sess:
            added, err = _parse_mcp(await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 4}))
            assert not err and added["total"] == 1372 and added["exceeds_profile_budget"] is True

            prev, err = _parse_mcp(await sess.call_tool("preview_order", {}))
            assert not err
            assert prev["exceeds_profile_budget"] is True
            assert prev["requires_budget_ack"] is True
            conf_id = prev["confirmation_id"]

            # Direct MCP place_order MUST fail until human REST confirmation
            blocked, b_err = _parse_mcp(await sess.call_tool("place_order", {"confirmation_id": conf_id}))
            assert b_err and blocked["code"] == "BUDGET_ACK_REQUIRED"

            # No MCP self-ack tool exists
            names = {t.name for t in (await sess.list_tools()).tools}
            assert "acknowledge_high_value_order" not in names

            # Human REST acknowledgement
            ack = httpx2.post(f"{base_url}/api/orders/{conf_id}/acknowledge", headers=hdrs, timeout=5.0)
            assert ack.status_code == 200 and ack.json()["budget_acknowledged"] is True

            # Modifying the cart after acknowledgement invalidates the confirmation
            await sess.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 3})
            stale, s_err = _parse_mcp(await sess.call_tool("place_order", {"confirmation_id": conf_id}))
            assert s_err and stale["code"] == "CART_MODIFIED_AFTER_PREVIEW"

            # Fresh preview (₹1,029 > ₹500) -> human REST ack -> MCP place_order succeeds
            prev2, err = _parse_mcp(await sess.call_tool("preview_order", {}))
            assert not err and prev2["requires_budget_ack"] is True
            conf2 = prev2["confirmation_id"]
            ack2 = httpx2.post(f"{base_url}/api/orders/{conf2}/acknowledge", headers=hdrs, timeout=5.0)
            assert ack2.status_code == 200 and ack2.json()["budget_acknowledged"] is True
            placed, err = _parse_mcp(await sess.call_tool("place_order", {"confirmation_id": conf2}))
            assert not err and placed["status"] == "PLACED" and placed["total"] == 1029

        # 2. Mid-checkout lowered default_budget also triggers BUDGET_ACK_REQUIRED
        tok_m = httpx2.post(
            f"{base_url}/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 1000},
            timeout=5.0,
        ).json()["token"]
        hdrs_m = {"Authorization": f"Bearer {tok_m}"}
        httpx2.post(f"{base_url}/api/cart/items", headers=hdrs_m, json={"dish_id": "D0001", "quantity": 2}, timeout=5.0)
        prev_m = httpx2.post(f"{base_url}/api/orders/preview", headers=hdrs_m, timeout=5.0).json()
        assert prev_m["total"] == 686 and prev_m["requires_budget_ack"] is False
        httpx2.patch(f"{base_url}/api/profile", headers=hdrs_m, json={"budget": 500}, timeout=5.0)
        blocked_m = httpx2.post(f"{base_url}/api/orders", headers=hdrs_m, json={"confirmation_id": prev_m["confirmation_id"]}, timeout=5.0)
        assert blocked_m.status_code == 409 and blocked_m.json()["error"]["code"] == "BUDGET_ACK_REQUIRED"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        test_app.dependency_overrides.clear()
        mcp_auth_mod.SessionLocal = orig_auth
        mcp_server_mod.SessionLocal = orig_srv
        eng.dispose()
