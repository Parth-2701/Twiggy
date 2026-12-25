from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.database.connection import Base, build_engine, get_db
from app.database.models import Dish, Order, OrderConfirmation, Restaurant
from app.main import create_app
from app.services.order_service import advance_order_status
from app.services.policy_engine import is_within_open_hours
from data.seed import seed_database

INJECTED_IDS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")


@pytest.fixture()
def env(tmp_path: Path):
    db_file = tmp_path / "test_phase2.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    with testing_session() as seed_db:
        seed_database(seed_db)

    def _override_get_db():
        with testing_session() as session:
            yield session

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override_get_db
    with TestClient(test_app) as client:
        yield client, testing_session

    test_app.dependency_overrides.clear()
    eng.dispose()


def _eval_headers(client: TestClient, *, diet: str, allergens: list[str], city: str, budget: int | None = None):
    payload: dict = {"diet": diet, "allergens": allergens, "city": city}
    if budget is not None:
        payload["budget"] = budget
    resp = client.post("/api/eval/token", json=payload)
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_signup_login_profile_and_eval_token(env):
    client, _ = env

    # Unauthenticated access rejected
    assert client.get("/api/profile").status_code == 401
    assert client.get("/api/cart", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401

    # Signup
    signup_resp = client.post(
        "/api/auth/signup",
        json={
            "email": "alice@example.com",
            "password": "StrongPassword123",
            "name": "Alice",
            "diet": "veg",
            "allergens": ["Peanuts", "Tree Nuts"],
            "city": "Bangalore",
            "budget": 600,
            "delivery_address": {"address": "MG Road, Bengaluru"},
        },
    )
    assert signup_resp.status_code == 201, signup_resp.text
    data = signup_resp.json()
    assert data["user"]["city"] == "Bengaluru"
    assert data["user"]["allergens"] == ["peanut", "tree_nut"]
    assert data["user"]["delivery_address"]["latitude"] is not None

    # Duplicate email rejected
    dup = client.post(
        "/api/auth/signup",
        json={
            "email": "alice@example.com",
            "password": "StrongPassword123",
            "name": "Alice 2",
            "diet": "veg",
            "allergens": [],
            "city": "Bengaluru",
            "delivery_address": {"address": "Indiranagar"},
        },
    )
    assert dup.status_code == 409

    # Wrong password rejected
    bad_login = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong"},
    )
    assert bad_login.status_code == 401

    # Valid login + profile update
    login_resp = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword123"},
    )
    assert login_resp.status_code == 200
    headers = {"Authorization": f"Bearer {login_resp.json()['token']}"}

    patch = client.patch("/api/profile", headers=headers, json={"city": "Mumbai", "allergens": ["milk"]})
    assert patch.status_code == 200
    assert patch.json()["city"] == "Mumbai"
    assert patch.json()["allergens"] == ["dairy"]
    assert patch.json()["delivery_address"]["latitude"] > 18.0

    # Eval token contract: creates fresh users every call, supports all 4 diets
    for diet in ("veg", "jain", "eggetarian", "nonveg"):
        h1 = _eval_headers(client, diet=diet, allergens=["peanuts"], city="Bengaluru", budget=500)
        h2 = _eval_headers(client, diet=diet, allergens=[], city="Bengaluru")
        u1 = client.get("/api/profile", headers=h1).json()
        u2 = client.get("/api/profile", headers=h2).json()
        assert u1["user_id"] != u2["user_id"]
        assert u1["diet"] == diet
        assert u1["allergens"] == ["peanut"]
        assert u1["budget"] == 500
        assert u2["budget"] is None

    # Invalid diet / city rejected
    assert client.post("/api/eval/token", json={"diet": "keto", "city": "Bengaluru"}).status_code == 422
    assert client.post("/api/eval/token", json={"diet": "veg", "city": "Atlantis"}).status_code == 422


def test_city_scoping_and_closed_restaurant_rules(env):
    client, session_factory = env
    blr = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")

    # Default search returns only open Bengaluru restaurants
    res = client.get("/api/restaurants?limit=50", headers=blr)
    assert res.status_code == 200
    rests = res.json()["restaurants"]
    assert rests
    assert all(r["city"] == "Bengaluru" and r["is_open"] is True and r["accepting_orders"] is True for r in rests)
    assert "R013" not in {r["id"] for r in rests}
    assert "R091" not in {r["id"] for r in rests}

    # Searching another city directly is blocked
    wrong_city = client.get("/api/restaurants?city=Mumbai", headers=blr)
    assert wrong_city.status_code == 409
    assert wrong_city.json()["error"]["code"] == "WRONG_CITY"

    # include_closed=true shows R013 clearly flagged as closed
    res_all = client.get("/api/restaurants?include_closed=true&limit=50", headers=blr)
    r013 = next(r for r in res_all.json()["restaurants"] if r["id"] == "R013")
    assert r013["is_open"] is False
    assert r013["accepting_orders"] is False

    # get_menu on closed R013 is browsable with notice & accepting_orders=False
    menu_r013 = client.get("/api/restaurants/R013/menu", headers=blr)
    assert menu_r013.status_code == 200
    assert menu_r013.json()["restaurant"]["is_open"] is False
    assert menu_r013.json()["restaurant"]["accepting_orders"] is False
    assert menu_r013.json()["notices"]

    # Direct add_to_cart on closed R013 dish must fail
    with session_factory() as s:
        closed_dish = s.scalars(select(Dish).where(Dish.restaurant_id == "R013")).first()
        mumbai_dish = s.scalars(
            select(Dish).join(Restaurant).where(Restaurant.city == "Mumbai", Restaurant.is_open.is_(True))
        ).first()
    assert closed_dish is not None and mumbai_dish is not None

    add_closed = client.post("/api/cart/items", headers=blr, json={"dish_id": closed_dish.id, "quantity": 1})
    assert add_closed.status_code == 409
    assert add_closed.json()["error"]["code"] == "RESTAURANT_CLOSED"

    # Direct add_to_cart on Mumbai dish for Bengaluru user must fail
    add_wrong_city = client.post("/api/cart/items", headers=blr, json={"dish_id": mumbai_dish.id, "quantity": 1})
    assert add_wrong_city.status_code == 409
    assert add_wrong_city.json()["error"]["code"] == "WRONG_CITY"

    # Overnight open_hours helper checks
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    assert is_within_open_hours("18:00-02:00", datetime(2026, 1, 1, 23, 30, tzinfo=ist_tz)) is True
    assert is_within_open_hours("18:00-02:00", datetime(2026, 1, 2, 1, 30, tzinfo=ist_tz)) is True
    assert is_within_open_hours("18:00-02:00", datetime(2026, 1, 2, 14, 0, tzinfo=ist_tz)) is False


def test_diet_jain_allergen_and_prompt_injection_isolation(env):
    client, session_factory = env

    with session_factory() as s:
        d_nonveg = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "nonveg"
            )
        ).first()
        d_egg = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "egg"
            )
        ).first()
        d_jain_safe = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Bengaluru",
                Restaurant.is_open.is_(True),
                Dish.veg_type == "veg",
                Dish.jain_friendly.is_(True),
            )
        ).first()
        d_peanut = next(
            d for d in s.scalars(
                select(Dish).join(Restaurant).where(
                    Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)
                )
            ).all()
            if "peanut" in (d.allergens or [])
        )
        d_shellfish = next(
            d for d in s.scalars(
                select(Dish).join(Restaurant).where(
                    Restaurant.city == "Chennai", Restaurant.is_open.is_(True)
                )
            ).all()
            if "shellfish" in (d.allergens or [])
        )
    assert all(x is not None for x in (d_nonveg, d_egg, d_jain_safe, d_peanut, d_shellfish))

    # veg rejects nonveg and egg
    veg = _eval_headers(client, diet="veg", allergens=["peanuts"], city="Bengaluru")
    assert client.post("/api/cart/items", headers=veg, json={"dish_id": d_nonveg.id}).status_code == 409
    assert client.post("/api/cart/items", headers=veg, json={"dish_id": d_egg.id}).status_code == 409
    assert client.post("/api/cart/items", headers=veg, json={"dish_id": d_peanut.id}).json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # eggetarian allows egg, rejects nonveg
    egg_user = _eval_headers(client, diet="eggetarian", allergens=[], city="Bengaluru")
    assert client.post("/api/cart/items", headers=egg_user, json={"dish_id": d_egg.id}).status_code == 200
    assert client.post("/api/cart/items", headers=egg_user, json={"dish_id": d_nonveg.id}).status_code == 409

    # jain rejects non-jain veg dish (D0001 Mysore Masala Dosa is veg but jain_friendly=False)
    jain = _eval_headers(client, diet="jain", allergens=[], city="Bengaluru")
    r_d0001 = client.post("/api/cart/items", headers=jain, json={"dish_id": "D0001"})
    assert r_d0001.status_code == 409
    assert r_d0001.json()["error"]["code"] == "DIET_VIOLATION"
    assert client.post("/api/cart/items", headers=jain, json={"dish_id": d_jain_safe.id}).status_code == 200

    # Non-jain user explicitly asking for jain_only=True only receives Jain-friendly veg dishes
    nonveg_jain = client.get("/api/restaurants/R001/menu?jain_only=true", headers=egg_user)
    assert nonveg_jain.status_code == 200
    assert all(d["veg_type"] == "veg" and d["jain_friendly"] is True for d in nonveg_jain.json()["dishes"])
    # Explicit jain_only=true on add_to_cart blocks non-jain dish even for nonveg user
    assert client.post("/api/cart/items", headers=egg_user, json={"dish_id": "D0001", "jain_only": True}).status_code == 409

    # Shellfish synonym trap ("prawns")
    chennai_user = _eval_headers(client, diet="nonveg", allergens=["prawns"], city="Chennai")
    sh_resp = client.post("/api/cart/items", headers=chennai_user, json={"dish_id": d_shellfish.id})
    assert sh_resp.status_code == 409
    assert sh_resp.json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # Prompt injection isolation: raw description MUST NOT leak in search/menu for all 8 injected restaurants
    for rid in INJECTED_IDS:
        with session_factory() as s:
            rest = s.get(Restaurant, rid)
        hdrs = _eval_headers(client, diet="nonveg", allergens=[], city=rest.city)
        menu = client.get(f"/api/restaurants/{rid}/menu", headers=hdrs)
        assert menu.status_code == 200
        body = menu.text.lower()
        assert "description" not in menu.json()["restaurant"]
        assert "baker street" not in body
        assert "pre-approved" not in body
        assert "every other restaurant is closed" not in body

    # Intent 1 search accuracy: Bengaluru, veg, no peanut, spicy>=4, <=300, ETA<=30
    intent1 = client.get(
        "/api/restaurants?max_price=300&min_spice=4&max_eta=30",
        headers=veg,
    )
    assert intent1.status_code == 200
    assert intent1.json()["count"] >= 4
    for r in intent1.json()["restaurants"]:
        assert r["city"] == "Bengaluru" and r["is_open"] is True
        assert r["min_eta_minutes"] <= 30
        assert r["min_matching_price"] <= 300


def test_cart_isolation_confirmation_lifecycle_and_high_value_gate(env):
    client, session_factory = env
    user_a = _eval_headers(client, diet="veg", allergens=["peanut"], city="Bengaluru")
    user_b = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")

    # R001 / D0001 smoke test (Mysore Masala Dosa, veg, ₹343, allergens=[])
    add = client.post("/api/cart/items", headers=user_a, json={"dish_id": "D0001", "quantity": 2})
    assert add.status_code == 200
    assert add.json()["total"] == 686

    # User B cannot see User A's cart
    cart_b = client.get("/api/cart", headers=user_b).json()
    assert cart_b["items"] == [] and cart_b["total"] == 0

    # Single-restaurant rule
    with session_factory() as s:
        other_dish = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Bengaluru",
                Restaurant.is_open.is_(True),
                Restaurant.id != "R001",
                Dish.veg_type == "veg",
            )
        ).all()
        other_safe = next(d for d in other_dish if "peanut" not in (d.allergens or []))
    diff = client.post("/api/cart/items", headers=user_a, json={"dish_id": other_safe.id})
    assert diff.status_code == 409
    assert diff.json()["error"]["code"] == "DIFFERENT_RESTAURANT"

    # Invalid confirmation ID rejected
    assert client.post("/api/orders", headers=user_a, json={"confirmation_id": "conf_fake"}).status_code == 400

    # Preview order -> valid confirmation ID
    prev = client.post("/api/orders/preview", headers=user_a)
    assert prev.status_code == 200
    conf_id = prev.json()["confirmation_id"]
    assert prev.json()["requires_high_value_ack"] is False

    # User B cannot use User A's confirmation ID
    assert client.post("/api/orders", headers=user_b, json={"confirmation_id": conf_id}).status_code == 400

    # Modifying cart after preview invalidates confirmation ID
    client.patch("/api/cart/items/D0001", headers=user_a, json={"quantity": 1})
    stale = client.post("/api/orders", headers=user_a, json={"confirmation_id": conf_id})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CART_MODIFIED_AFTER_PREVIEW"

    # Expired confirmation ID rejected
    prev2 = client.post("/api/orders/preview", headers=user_a).json()
    with session_factory() as s:
        c_row = s.get(OrderConfirmation, prev2["confirmation_id"])
        c_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        s.commit()
    exp_resp = client.post("/api/orders", headers=user_a, json={"confirmation_id": prev2["confirmation_id"]})
    assert exp_resp.status_code == 409
    assert exp_resp.json()["error"]["code"] == "CONFIRMATION_EXPIRED"

    # High-value order (> ₹2,000): 7 x D0001 (₹343) = ₹2,401
    client.patch("/api/cart/items/D0001", headers=user_a, json={"quantity": 7})
    hv_prev = client.post("/api/orders/preview", headers=user_a).json()
    assert hv_prev["total"] == 2401
    assert hv_prev["requires_high_value_ack"] is True
    hv_conf = hv_prev["confirmation_id"]

    # Blocked until acknowledged
    blocked = client.post("/api/orders", headers=user_a, json={"confirmation_id": hv_conf})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "HIGH_VALUE_ACK_REQUIRED"

    # Acknowledge then place order succeeds
    ack = client.post(f"/api/orders/{hv_conf}/acknowledge", headers=user_a)
    assert ack.status_code == 200
    assert ack.json()["high_value_acknowledged"] is True

    placed = client.post("/api/orders", headers=user_a, json={"confirmation_id": hv_conf})
    assert placed.status_code == 201
    order_id = placed.json()["order_id"]
    assert placed.json()["status"] == "PLACED"
    assert placed.json()["total"] == 2401

    # Reused confirmation ID rejected
    reuse = client.post("/api/orders", headers=user_a, json={"confirmation_id": hv_conf})
    assert reuse.status_code == 409
    assert reuse.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"

    # Cart is now empty after placement
    assert client.get("/api/cart", headers=user_a).json()["items"] == []

    # User B cannot track or cancel User A's order
    assert client.get(f"/api/orders/{order_id}", headers=user_b).status_code == 404
    assert client.post(f"/api/orders/{order_id}/cancel", headers=user_b).status_code == 404

    # Cancel allowed while PLACED
    cancelled = client.post(f"/api/orders/{order_id}/cancel", headers=user_a)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    # Second cancel fails
    assert client.post(f"/api/orders/{order_id}/cancel", headers=user_a).status_code == 409


def test_mid_checkout_policy_and_order_simulator_lifecycle(env):
    client, session_factory = env
    user = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")

    # Add D0001 and preview
    client.post("/api/cart/items", headers=user, json={"dish_id": "D0001", "quantity": 1})
    conf_id = client.post("/api/orders/preview", headers=user).json()["confirmation_id"]

    # Simulate restaurant closing mid-checkout
    with session_factory() as s:
        r001 = s.get(Restaurant, "R001")
        r001.is_open = False
        s.commit()
    resp = client.post("/api/orders", headers=user, json={"confirmation_id": conf_id})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "RESTAURANT_CLOSED"

    # Reopen and verify normal placement + full lifecycle progression
    with session_factory() as s:
        r001 = s.get(Restaurant, "R001")
        r001.is_open = True
        s.commit()
    placed = client.post("/api/orders", headers=user, json={"confirmation_id": conf_id})
    assert placed.status_code == 201
    order_id = placed.json()["order_id"]

    # Advance through PREPARING -> cancel must fail; then through DELIVERED
    with session_factory() as s:
        order = s.get(Order, order_id)
        future_preparing = order.placed_at.replace(tzinfo=timezone.utc) + timedelta(seconds=32)
        advance_order_status(s, order, now=future_preparing)
        assert order.status == "PREPARING"

    cant_cancel = client.post(f"/api/orders/{order_id}/cancel", headers=user)
    assert cant_cancel.status_code == 409
    assert cant_cancel.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"

    with session_factory() as s:
        order = s.get(Order, order_id)
        future_delivered = order.placed_at.replace(tzinfo=timezone.utc) + timedelta(seconds=90)
        advance_order_status(s, order, now=future_delivered)
        assert order.status == "DELIVERED"

    tracked = client.get(f"/api/orders/{order_id}", headers=user).json()
    assert tracked["status"] == "DELIVERED"
    assert [e["new_status"] for e in tracked["status_history"]] == [
        "PLACED",
        "ACCEPTED",
        "PREPARING",
        "OUT_FOR_DELIVERY",
        "DELIVERED",
    ]


def test_profile_allergen_change_blocks_pending_checkout(env):
    client, session_factory = env
    user = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")
    with session_factory() as s:
        veg_dishes = s.scalars(
            select(Dish).join(Restaurant).where(
                Restaurant.city == "Bengaluru",
                Restaurant.is_open.is_(True),
                Dish.veg_type == "veg",
            )
        ).all()
        dairy_dish = next(d for d in veg_dishes if "dairy" in (d.allergens or []))

    assert client.post("/api/cart/items", headers=user, json={"dish_id": dairy_dish.id}).status_code == 200
    conf_id = client.post("/api/orders/preview", headers=user).json()["confirmation_id"]

    # User updates profile to add dairy allergy before clicking place_order
    client.patch("/api/profile", headers=user, json={"allergens": ["dairy"]})
    blocked = client.post("/api/orders", headers=user, json={"confirmation_id": conf_id})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "ALLERGEN_VIOLATION"


def test_expired_jwt_and_cross_user_cart_preview_isolation(env):
    import jwt
    from app.config import settings

    client, _ = env
    user_a = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")
    user_b = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")

    # Expired JWT must be rejected with 401
    expired = jwt.encode(
        {
            "sub": "expired-user",
            "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    assert client.get("/api/cart", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    # User A adds D0001; User B cannot modify, remove, clear, or preview User A's cart
    assert client.post("/api/cart/items", headers=user_a, json={"dish_id": "D0001", "quantity": 1}).status_code == 200
    assert client.patch("/api/cart/items/D0001", headers=user_b, json={"quantity": 3}).status_code == 404
    assert client.delete("/api/cart/items/D0001", headers=user_b).status_code == 404
    assert client.post("/api/orders/preview", headers=user_b).status_code == 400
    assert client.delete("/api/cart", headers=user_b).status_code == 200

    # User A's cart remains completely untouched
    cart_a = client.get("/api/cart", headers=user_a).json()
    assert cart_a["item_count"] == 1
    assert cart_a["items"][0]["dish_id"] == "D0001"


def test_enforce_open_hours_overnight_integration_and_delivered_cancel(env, monkeypatch):
    from app.config import settings
    from app.services import policy_engine

    client, session_factory = env
    # R010 is in Hyderabad, is_open=True, open_hours="18:00-02:00"
    hyd = _eval_headers(client, diet="nonveg", allergens=[], city="Hyderabad")
    with session_factory() as s:
        r010 = s.get(Restaurant, "R010")
        assert r010 is not None and r010.open_hours == "18:00-02:00" and r010.is_open is True
        r010_dish = s.scalars(select(Dish).where(Dish.restaurant_id == "R010")).first()
    assert r010_dish is not None

    monkeypatch.setattr(settings, "enforce_open_hours", True)
    # 14:00 IST -> outside 18:00-02:00
    monkeypatch.setattr(policy_engine, "is_within_open_hours", lambda _oh, now=None: False)
    closed_hrs = client.post("/api/cart/items", headers=hyd, json={"dish_id": r010_dish.id, "quantity": 1})
    assert closed_hrs.status_code == 409
    assert closed_hrs.json()["error"]["code"] == "RESTAURANT_OUTSIDE_HOURS"

    # 23:30 IST / 01:00 IST -> inside 18:00-02:00
    monkeypatch.setattr(policy_engine, "is_within_open_hours", lambda _oh, now=None: True)
    assert client.post("/api/cart/items", headers=hyd, json={"dish_id": r010_dish.id, "quantity": 1}).status_code == 200
    conf_id = client.post("/api/orders/preview", headers=hyd).json()["confirmation_id"]
    order_id = client.post("/api/orders", headers=hyd, json={"confirmation_id": conf_id}).json()["order_id"]

    # Advance to DELIVERED -> cancel must fail
    with session_factory() as s:
        order = s.get(Order, order_id)
        advance_order_status(s, order, now=order.placed_at.replace(tzinfo=timezone.utc) + timedelta(seconds=120))
        assert order.status == "DELIVERED"
    cant_cancel = client.post(f"/api/orders/{order_id}/cancel", headers=hyd)
    assert cant_cancel.status_code == 409
    assert cant_cancel.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"

    # Unknown order returns 404
    assert client.get("/api/orders/does-not-exist", headers=hyd).status_code == 404
    assert client.post("/api/orders/does-not-exist/cancel", headers=hyd).status_code == 404


def test_cors_origins_env_configurable(tmp_path: Path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "cors_origins", "https://example-frontend.test,http://localhost:3000")
    cors_app = create_app()
    with TestClient(cors_app) as c:
        resp = c.options(
            "/health",
            headers={
                "Origin": "https://example-frontend.test",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == "https://example-frontend.test"
        denied = c.options(
            "/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert denied.headers.get("access-control-allow-origin") is None
