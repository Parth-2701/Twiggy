from __future__ import annotations

import json
import socket
import threading
import time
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
