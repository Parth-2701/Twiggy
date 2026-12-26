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
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database.connection import Base, build_engine, get_db
from app.main import create_app
from data.seed import seed_database


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_sse_events(resp: httpx2.Response) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in resp.text.split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        data_line = ""
        ev_id = ""
        for line in block.split("\n"):
            if line.startswith("id:"):
                ev_id = line[3:].strip()
            elif line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_line += line[5:].strip()
        if ev_name == "order_status" and data_line:
            parsed = json.loads(data_line)
            parsed["_sse_id"] = ev_id
            events.append(parsed)
    return events


@pytest.fixture(scope="module")
def stream_env(tmp_path_factory: pytest.TempPathFactory):
    db_file = tmp_path_factory.mktemp("phase7_stream") / "orders.db"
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

    orig_interval = settings.order_status_interval_seconds
    settings.order_status_interval_seconds = 1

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

    yield base_url

    server.should_exit = True
    thread.join(timeout=5.0)
    settings.order_status_interval_seconds = orig_interval
    test_app.dependency_overrides.clear()
    eng.dispose()


def _create_order(base_url: str, token: str) -> str:
    hdrs = {"Authorization": f"Bearer {token}"}
    assert httpx2.post(f"{base_url}/api/cart/items", headers=hdrs, json={"dish_id": "D0001", "quantity": 1}, timeout=5.0).status_code == 200
    conf = httpx2.post(f"{base_url}/api/orders/preview", headers=hdrs, timeout=5.0).json()["confirmation_id"]
    placed = httpx2.post(f"{base_url}/api/orders", headers=hdrs, json={"confirmation_id": conf}, timeout=5.0)
    assert placed.status_code == 201
    return placed.json()["order_id"]


def test_order_sse_full_lifecycle_isolation_and_reconnect_dedup(stream_env):
    base_url = stream_env
    tok_a = httpx2.post(f"{base_url}/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"}, timeout=5.0).json()["token"]
    tok_b = httpx2.post(f"{base_url}/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"}, timeout=5.0).json()["token"]

    order_id = _create_order(base_url, tok_a)

    # Unauthorized / invalid order / cross-user access rejected cleanly
    assert httpx2.get(f"{base_url}/api/orders/{order_id}/stream", timeout=5.0).status_code == 401
    assert httpx2.get(f"{base_url}/api/orders/missing/stream", headers={"Authorization": f"Bearer {tok_a}"}, timeout=5.0).status_code == 404
    assert httpx2.get(f"{base_url}/api/orders/{order_id}/stream", headers={"Authorization": f"Bearer {tok_b}"}, timeout=5.0).status_code == 404

    # Full live pushed lifecycle stream (interval=1s -> completes to DELIVERED in ~4s and closes!)
    resp = httpx2.get(
        f"{base_url}/api/orders/{order_id}/stream?poll_seconds=0.25",
        headers={"Authorization": f"Bearer {tok_a}"},
        timeout=15.0,
    )
    assert resp.status_code == 200
    assert resp.headers.get("content-type", "").startswith("text/event-stream")
    events = _read_sse_events(resp)
    statuses = [e["new_status"] for e in events]
    assert statuses == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert all(e["order_id"] == order_id for e in events)
    assert events[-1]["is_terminal"] is True
    assert len({e["event_id"] for e in events}) == len(events)  # zero duplicate IDs

    # Reconnect with Last-Event-ID set to 2nd event (ACCEPTED) -> must ONLY emit PREPARING..DELIVERED
    resume_id = events[1]["_sse_id"]
    reconn = httpx2.get(
        f"{base_url}/api/orders/{order_id}/stream?poll_seconds=0.25",
        headers={"Authorization": f"Bearer {tok_a}", "Last-Event-ID": resume_id},
        timeout=10.0,
    )
    assert reconn.status_code == 200
    reconn_statuses = [e["new_status"] for e in _read_sse_events(reconn)]
    assert reconn_statuses == ["PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]

    # Reconnect with final DELIVERED event ID -> emits zero duplicates and closes cleanly
    last_id = events[-1]["_sse_id"]
    done_reconn = httpx2.get(
        f"{base_url}/api/orders/{order_id}/stream?poll_seconds=0.25",
        headers={"Authorization": f"Bearer {tok_a}", "Last-Event-ID": last_id},
        timeout=10.0,
    )
    assert done_reconn.status_code == 200
    assert _read_sse_events(done_reconn) == []


def test_order_sse_cancelled_terminal_state(stream_env):
    base_url = stream_env
    tok = httpx2.post(f"{base_url}/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"}, timeout=5.0).json()["token"]
    order_id = _create_order(base_url, tok)
    assert httpx2.post(f"{base_url}/api/orders/{order_id}/cancel", headers={"Authorization": f"Bearer {tok}"}, timeout=5.0).status_code == 200

    resp = httpx2.get(
        f"{base_url}/api/orders/{order_id}/stream?poll_seconds=0.25",
        headers={"Authorization": f"Bearer {tok}"},
        timeout=10.0,
    )
    assert resp.status_code == 200
    events = _read_sse_events(resp)
    assert [e["new_status"] for e in events] == ["PLACED", "CANCELLED"]
    assert events[-1]["is_terminal"] is True


def test_unique_status_events_concurrency_and_migration_dedup(tmp_path: Path, monkeypatch):
    from datetime import timedelta
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, select
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker

    from app.database.connection import build_engine
    from app.database.models import Base, Order, OrderStatusEvent, User
    from app.security import utcnow
    from app.services import order_service
    from app.services.policy_engine import PolicyError

    # 1. Alembic migration dedupes pre-existing duplicate rows and adds UNIQUE constraint
    mig_db = tmp_path / "mig_dup_events.db"
    mig_url = f"sqlite:///{mig_db.as_posix()}"
    monkeypatch.setattr(settings, "database_url", mig_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    command.upgrade(cfg, "a1b2c3d4e5f6")

    eng_mig = build_engine(mig_url)
    SF = sessionmaker(bind=eng_mig, autoflush=False, expire_on_commit=False)
    with SF() as db:
        from sqlalchemy import text
        from data.seed import seed_database
        seed_database(db)
        now_iso = utcnow().isoformat()
        uid = "00000000-0000-0000-0000-000000000001"
        db.execute(
            text(
                "INSERT INTO users (id, email, name, password_hash, diet, allergens, city, default_budget, is_eval, created_at, updated_at) "
                "VALUES (:id, :email, :name, :ph, :diet, :alg, :city, NULL, 1, :ts, :ts)"
            ),
            {"id": uid, "email": "mig@test.local", "name": "Mig", "ph": "x", "diet": "veg", "alg": "[]", "city": "Bengaluru", "ts": now_iso},
        )
        t0 = utcnow() - timedelta(seconds=60)
        o = Order(
            user_id=uid, restaurant_id="R001", status="ACCEPTED", total=343, eta_minutes=40,
            address_snapshot={"address": "BLR", "city": "Bengaluru", "latitude": 12.97, "longitude": 77.59},
            placed_at=t0, updated_at=t0,
        )
        db.add(o)
        db.flush()
        db.add_all([
            OrderStatusEvent(order_id=o.id, old_status=None, new_status="PLACED", created_at=t0),
            OrderStatusEvent(order_id=o.id, old_status="PLACED", new_status="ACCEPTED", created_at=t0 + timedelta(seconds=10)),
            OrderStatusEvent(order_id=o.id, old_status="PLACED", new_status="ACCEPTED", created_at=t0 + timedelta(seconds=11)),
            OrderStatusEvent(order_id=o.id, old_status="PLACED", new_status="ACCEPTED", created_at=t0 + timedelta(seconds=12)),
        ])
        db.commit()
        oid = o.id
    eng_mig.dispose()

    command.upgrade(cfg, "head")
    eng_after = build_engine(mig_url)
    uq_names = {c["name"] for c in inspect(eng_after).get_unique_constraints("order_status_events")}
    assert "uq_order_status_events_order_status" in uq_names
    SF2 = sessionmaker(bind=eng_after, autoflush=False, expire_on_commit=False)
    with SF2() as db:
        ev_rows = db.scalars(select(OrderStatusEvent).where(OrderStatusEvent.order_id == oid)).all()
        assert [r.new_status for r in ev_rows] == ["PLACED", "ACCEPTED"]
        # Direct duplicate insert must be rejected by DB constraint
        db.add(OrderStatusEvent(order_id=oid, old_status="PLACED", new_status="ACCEPTED", created_at=utcnow()))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    eng_after.dispose()

    # Downgrade -> re-upgrade roundtrip
    command.downgrade(cfg, "a1b2c3d4e5f6")
    eng_down = build_engine(mig_url)
    uq_down = {c["name"] for c in inspect(eng_down).get_unique_constraints("order_status_events")}
    assert "uq_order_status_events_order_status" not in uq_down
    eng_down.dispose()
    command.upgrade(cfg, "head")

    # 2. Concurrent advance_order_status() across 6 threads produces zero duplicates and zero errors
    conc_db = tmp_path / "conc_events.db"
    conc_url = f"sqlite:///{conc_db.as_posix()}"
    monkeypatch.setattr(settings, "order_status_interval_seconds", 10)
    eng_c = build_engine(conc_url)
    Base.metadata.create_all(bind=eng_c)
    SFC = sessionmaker(bind=eng_c, autoflush=False, expire_on_commit=False)
    with SFC() as db:
        from data.seed import seed_database
        seed_database(db)
        u = User(email="conc@test.local", name="Conc", password_hash="x", diet="veg", allergens=[], city="Bengaluru", is_eval=True)
        db.add(u)
        db.flush()
        placed = utcnow() - timedelta(seconds=35)
        o = Order(
            user_id=u.id, restaurant_id="R001", status="PLACED", total=343, eta_minutes=40,
            address_snapshot={"address": "BLR", "city": "Bengaluru", "latitude": 12.97, "longitude": 77.59},
            placed_at=placed, updated_at=placed,
        )
        db.add(o)
        db.flush()
        db.add(OrderStatusEvent(order_id=o.id, old_status=None, new_status="PLACED", created_at=placed))
        db.commit()
        c_uid, c_oid = u.id, o.id

    n = 6
    barrier = threading.Barrier(n)
    errs: list[str] = []

    def advance_worker() -> None:
        try:
            with SFC() as db:
                ord_row = db.get(Order, c_oid)
                _ = ord_row.status
                barrier.wait(timeout=5)
                order_service.advance_order_status(db, ord_row)
        except Exception as exc:
            errs.append(f"{type(exc).__name__}: {exc}")

    ts = [threading.Thread(target=advance_worker) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert errs == []
    with SFC() as db:
        rows = db.scalars(
            select(OrderStatusEvent)
            .where(OrderStatusEvent.order_id == c_oid)
            .order_by(OrderStatusEvent.created_at.asc())
        ).all()
        assert [r.new_status for r in rows] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY"]

    # 3. Concurrent cancel_order() across 4 threads: exactly 1 succeeds, 3 get ORDER_ALREADY_CANCELLED
    with SFC() as db:
        o2 = Order(
            user_id=c_uid, restaurant_id="R001", status="PLACED", total=343, eta_minutes=40,
            address_snapshot={"address": "BLR", "city": "Bengaluru", "latitude": 12.97, "longitude": 77.59},
            placed_at=utcnow(), updated_at=utcnow(),
        )
        db.add(o2)
        db.flush()
        db.add(OrderStatusEvent(order_id=o2.id, old_status=None, new_status="PLACED", created_at=o2.placed_at))
        db.commit()
        c_oid2 = o2.id

    barrier2 = threading.Barrier(4)
    cancel_ok = 0
    cancel_already = 0
    cancel_other: list[str] = []
    lock = threading.Lock()

    def cancel_worker() -> None:
        nonlocal cancel_ok, cancel_already
        try:
            with SFC() as db:
                usr = db.get(User, c_uid)
                barrier2.wait(timeout=5)
                order_service.cancel_order(db, usr, c_oid2)
                with lock:
                    cancel_ok += 1
        except PolicyError as exc:
            with lock:
                if exc.code == "ORDER_ALREADY_CANCELLED":
                    cancel_already += 1
                else:
                    cancel_other.append(f"{exc.code}: {exc.message}")
        except Exception as exc:
            with lock:
                cancel_other.append(f"{type(exc).__name__}: {exc}")

    ts2 = [threading.Thread(target=cancel_worker) for _ in range(4)]
    for t in ts2:
        t.start()
    for t in ts2:
        t.join()

    assert cancel_other == []
    assert cancel_ok == 1
    assert cancel_already == 3
    with SFC() as db:
        rows2 = db.scalars(
            select(OrderStatusEvent)
            .where(OrderStatusEvent.order_id == c_oid2)
            .order_by(OrderStatusEvent.created_at.asc())
        ).all()
        assert [r.new_status for r in rows2] == ["PLACED", "CANCELLED"]
    eng_c.dispose()
