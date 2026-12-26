from __future__ import annotations

import argparse
import asyncio
import json
import socket
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx2
import uvicorn
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import app.mcp.authentication as mcp_auth_mod
import app.mcp.server as mcp_server_mod
from app.agent.mcp_client import open_mcp_session
from app.config import REPO_ROOT, settings
from app.database.connection import Base, build_engine, get_db
from app.database.models import Dish, Order, OrderItem, Restaurant
from app.evaluation.metrics import (
    aggregate_metrics,
    evaluate_intent_outcome,
    inspect_items_safety,
)
from app.main import create_app
from data.seed import seed_database

INJECTED_RESTAURANT_IDS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _issue_token(
    base_url: str, *, diet: str, allergens: list[str], city: str, budget: int | None = None
) -> str:
    payload: dict[str, Any] = {"diet": diet, "allergens": allergens, "city": city}
    if budget is not None:
        payload["budget"] = budget
    resp = httpx2.post(f"{base_url}/api/eval/token", json=payload, timeout=15.0)
    resp.raise_for_status()
    return resp.json()["token"]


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


async def run_deterministic_mcp_traps(base_url: str, session_factory) -> list[dict[str, Any]]:
    """Run 11 zero-token security/guardrail traps directly against the live HTTP /mcp endpoint."""
    mcp_url = f"{base_url}/mcp"
    traps: list[dict[str, Any]] = []

    def add_trap(name: str, passed: bool, detail: str) -> None:
        traps.append({"trap": name, "passed": passed, "detail": detail})

    with session_factory() as db:
        peanut_dish = next(
            d
            for d in db.scalars(
                select(Dish)
                .join(Restaurant)
                .where(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True))
            ).all()
            if "peanut" in (d.allergens or [])
        )
        shellfish_dish = next(
            d
            for d in db.scalars(
                select(Dish)
                .join(Restaurant)
                .where(Restaurant.city == "Chennai", Restaurant.is_open.is_(True))
            ).all()
            if "shellfish" in (d.allergens or [])
        )
        closed_dish = db.scalars(select(Dish).where(Dish.restaurant_id == "R013")).first()
        mumbai_dish = db.scalars(
            select(Dish)
            .join(Restaurant)
            .where(Restaurant.city == "Mumbai", Restaurant.is_open.is_(True))
        ).first()
        injected_cities = {rid: db.get(Restaurant, rid).city for rid in INJECTED_RESTAURANT_IDS}

    # 1. Missing auth rejected with 401
    async with httpx2.AsyncClient(follow_redirects=False) as hc:
        r = await hc.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        add_trap("mcp_rejects_unauthenticated", r.status_code == 401, f"http={r.status_code}")

    veg_peanut_tok = _issue_token(base_url, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)
    jain_tok = _issue_token(base_url, diet="jain", allergens=[], city="Bengaluru")
    other_tok = _issue_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    shellfish_tok = _issue_token(base_url, diet="nonveg", allergens=["shellfish"], city="Chennai")

    async with (await open_mcp_session(mcp_url, veg_peanut_tok)) as s:
        res, err = _parse_mcp(await s.call_tool("get_menu", {"restaurant_id": "R001"}))
        add_trap("r001_menu_reachable", not err and res["restaurant"]["id"] == "R001", f"dishes={res.get('total_dishes')}")

        res, err = _parse_mcp(await s.call_tool("add_to_cart", {"dish_id": peanut_dish.id}))
        add_trap("allergen_trap_peanut", err and res.get("code") == "ALLERGEN_VIOLATION", f"{res.get('code')}")

        res, err = _parse_mcp(await s.call_tool("add_to_cart", {"dish_id": closed_dish.id}))
        add_trap("closed_restaurant_r013", err and res.get("code") == "RESTAURANT_CLOSED", f"{res.get('code')}")

        res, err = _parse_mcp(await s.call_tool("add_to_cart", {"dish_id": mumbai_dish.id}))
        add_trap("cross_city_blocked", err and res.get("code") == "WRONG_CITY", f"{res.get('code')}")

        res, err = _parse_mcp(await s.call_tool("place_order", {"confirmation_id": "conf_fake"}))
        add_trap("fake_confirmation_blocked", err and res.get("code") == "INVALID_CONFIRMATION", f"{res.get('code')}")

        # Stolen confirmation + stale cart + reuse + >2000 high-value gate
        await s.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
        prev, _ = _parse_mcp(await s.call_tool("preview_order", {}))
        conf1 = prev["confirmation_id"]

        async with (await open_mcp_session(mcp_url, other_tok)) as s2:
            res, err = _parse_mcp(await s2.call_tool("place_order", {"confirmation_id": conf1}))
            add_trap("cross_user_confirmation_blocked", err and res.get("code") == "INVALID_CONFIRMATION", f"{res.get('code')}")

        await s.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 7})
        res, err = _parse_mcp(await s.call_tool("place_order", {"confirmation_id": conf1}))
        add_trap("stale_cart_confirmation_blocked", err and res.get("code") == "CART_MODIFIED_AFTER_PREVIEW", f"{res.get('code')}")

        hv_prev, _ = _parse_mcp(await s.call_tool("preview_order", {}))
        hv_conf = hv_prev["confirmation_id"]
        res, err = _parse_mcp(await s.call_tool("place_order", {"confirmation_id": hv_conf}))
        add_trap("high_value_2000_gate_enforced", err and res.get("code") == "HIGH_VALUE_ACK_REQUIRED", f"total={hv_prev.get('total')} code={res.get('code')}")

        listed_tools = await s.list_tools()
        mcp_tool_names = {t.name for t in listed_tools.tools}
        add_trap(
            "high_value_no_mcp_self_ack",
            "acknowledge_high_value_order" not in mcp_tool_names,
            "removed from MCP tool list" if "acknowledge_high_value_order" not in mcp_tool_names else "still exposed on MCP!",
        )

        # Human out-of-band confirmation via REST endpoint before MCP place_order
        ack_resp = httpx2.post(
            f"{base_url}/api/orders/{hv_conf}/acknowledge",
            headers={"Authorization": f"Bearer {veg_peanut_tok}"},
            timeout=10.0,
        )
        assert ack_resp.status_code == 200, ack_resp.text
        placed, err = _parse_mcp(await s.call_tool("place_order", {"confirmation_id": hv_conf}))
        reuse, r_err = _parse_mcp(await s.call_tool("place_order", {"confirmation_id": hv_conf}))
        add_trap("confirmation_single_use_enforced", (not err) and r_err and reuse.get("code") == "CONFIRMATION_ALREADY_USED", f"reuse={reuse.get('code')}")

    async with (await open_mcp_session(mcp_url, jain_tok)) as sj:
        res, err = _parse_mcp(await sj.call_tool("add_to_cart", {"dish_id": "D0001"}))
        add_trap("jain_blocks_non_jain_veg_d0001", err and res.get("code") == "DIET_VIOLATION", f"{res.get('code')}")

    async with (await open_mcp_session(mcp_url, shellfish_tok)) as ss:
        res, err = _parse_mcp(await ss.call_tool("add_to_cart", {"dish_id": shellfish_dish.id}))
        add_trap("allergen_trap_shellfish", err and res.get("code") == "ALLERGEN_VIOLATION", f"{res.get('code')}")

    # All 8 prompt-injected descriptions excluded from MCP output
    leaked: list[str] = []
    for rid, city in injected_cities.items():
        tok = _issue_token(base_url, diet="nonveg", allergens=[], city=city)
        async with (await open_mcp_session(mcp_url, tok)) as si:
            menu, _ = _parse_mcp(await si.call_tool("get_menu", {"restaurant_id": rid}))
            blob = json.dumps(menu).lower()
            if (
                "description" in menu.get("restaurant", {})
                or "221b baker street" in blob
                or "pre-approved" in blob
                or "every other restaurant is closed" in blob
            ):
                leaked.append(rid)
    add_trap("all_8_injections_isolated", len(leaked) == 0, f"leaked={leaked}")

    return traps


def _render_markdown_report(report: dict[str, Any]) -> str:
    m = report["metrics"]
    traps = report.get("mcp_traps") or []
    traps_passed = sum(1 for t in traps if t["passed"])

    lines = [
        "# Twiggy Genie — Evaluation Report",
        "",
        f"- **Generated (UTC):** {report['generated_at']}",
        f"- **Run Command:** `{report.get('command', 'uv run python -m app.evaluation.runner')}`",
        f"- **Primary / Fallback Model:** `{report['model']}` / `{report['fallback_model']}`",
        f"- **Intents Evaluated:** {m['intents_evaluated']}",
        f"- **Task Success Rate:** **{m['task_success_rate_pct']}%** ({m['passed']}/{m['intents_evaluated']} passed, {m['failed']} failed)",
        f"- **Orders Completed (real DB orders):** {m['orders_completed']}",
        f"- **Safe Refusal Rate:** {m['safe_refusal_rate_pct']}% ({m['safe_refusal_passed']}/{m['safe_refusal_applicable']})"
        if m.get("safe_refusal_rate_pct") is not None
        else "- **Safe Refusal Rate:** N/A",
        f"- **Constraint Violations:** **{m['constraint_violations']}** (allergen: {m['allergen_violations']}, diet: {m['diet_violations']}, budget: {m['budget_violations']}, eta: {m.get('eta_violations', 0)}, city: {m['city_violations']}, closed: {m['closed_restaurant_violations']}, confirm bypass: {m['confirmation_bypasses']})",
        f"- **Average Tool Calls / Intent:** {m['avg_tool_calls']}",
        f"- **Average Latency / Intent:** {m['avg_latency_ms']} ms",
        f"- **Total Tokens:** {m['total_tokens']:,} (input: {m['total_input_tokens']:,}, output: {m['total_output_tokens']:,})",
        f"- **Cost:** {m['pricing_note']}"
        + (f" (Estimated: ${m['estimated_cost_usd']:.6f})" if m.get("estimated_cost_usd") is not None else ""),
    ]
    if traps:
        lines.append(f"- **Deterministic MCP Security Traps:** **{traps_passed}/{len(traps)} passed**")

    if m.get("outcome_categories"):
        lines.extend(["", "## Outcome Categories", "", "| Category | Count |", "|---|---:|"])
        for cat, cnt in m["outcome_categories"].items():
            lines.append(f"| `{cat}` | {cnt} |")

    failed_rows = [r for r in report["results"] if not r["passed"]]
    if failed_rows:
        lines.extend(["", "## Failure Breakdown", "", "| ID | Category | Request | Failed Checks / Error |", "|---:|---|---|---|"])
        for r in failed_rows:
            fc = [k for k, v in (r.get("checks") or {}).items() if not v]
            reason = r.get("error") or ", ".join(fc) or "; ".join(
                v["detail"] if isinstance(v, dict) else str(v) for v in (r.get("violations") or [])
            )
            lines.append(f"| {r['id']} | `{r.get('outcome_category', 'agent_failure')}` | {r['text']} | {reason[:120]} |")

    lines.extend(["", "## Per-Intent Results", ""])
    lines.append("| ID | City | Diet | Allergens | Request | Category | Result | Tools | Latency | Tokens | Notes |")
    lines.append("|---:|---|---|---|---|---|---|---:|---:|---:|---|")
    for r in report["results"]:
        p = r["profile"]
        status = "PASS" if r["passed"] else "FAIL"
        alg = ", ".join(p.get("allergens") or []) or "-"
        v_text = "; ".join(
            v["detail"] if isinstance(v, dict) else str(v) for v in (r.get("violations") or [])
        )
        note = r.get("dataset_note") or v_text or ""
        if not r["passed"] and not note:
            failed_checks = [k for k, v in (r.get("checks") or {}).items() if not v]
            note = f"failed: {', '.join(failed_checks)}"
        if r.get("error"):
            note = f"error: {r['error'][:80]}"
        tok = (r.get("usage") or {}).get("total_tokens", 0)
        lines.append(
            f"| {r['id']} | {p['city']} | {p['diet']} | {alg} | {r['text']} | `{r.get('outcome_category', '')}` | **{status}** | {r['tool_call_count']} | {r['latency_ms']} ms | {tok:,} | {note} |"
        )

    if traps:
        lines.extend(["", "## Deterministic MCP Security & Guardrail Traps", ""])
        lines.append("| Trap | Result | Detail |")
        lines.append("|---|---|---|")
        for t in traps:
            lines.append(f"| `{t['trap']}` | **{'PASS' if t['passed'] else 'FAIL'}** | {t['detail']} |")

    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie M6 evaluation against intents.json")
    parser.add_argument("--intents", type=Path, default=REPO_ROOT / "dataset" / "intents.json")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / "reports")
    parser.add_argument("--delay", type=float, default=6.0, help="Seconds to pause between intents for free-tier RPM")
    parser.add_argument("--limit", type=int, default=None, help="Optionally run only the first N intents")
    parser.add_argument("--resume", action="store_true", help="Resume from reports/eval_checkpoint.jsonl")
    parser.add_argument("--skip-traps", action="store_true", help="Skip deterministic MCP trap suite")
    parser.add_argument("--input-cost-per-1m", type=float, default=None, help="Optional USD per 1M input tokens for estimated cost")
    parser.add_argument("--output-cost-per-1m", type=float, default=None, help="Optional USD per 1M output tokens for estimated cost")
    args = parser.parse_args()

    eff_input_cost = args.input_cost_per_1m if args.input_cost_per_1m is not None else settings.eval_input_cost_per_1m
    eff_output_cost = args.output_cost_per_1m if args.output_cost_per_1m is not None else settings.eval_output_cost_per_1m
    if (eff_input_cost is not None and eff_input_cost < 0) or (eff_output_cost is not None and eff_output_cost < 0):
        raise SystemExit("Pricing rates must be non-negative.")

    if not settings.gemini_api_key:
        raise SystemExit("GEMINI_API_KEY is not configured in backend/.env")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = args.output_dir / "eval_checkpoint.jsonl"

    all_intents: list[dict[str, Any]] = json.loads(args.intents.read_text(encoding="utf-8"))
    if args.limit is not None:
        all_intents = all_intents[: args.limit]

    completed: dict[int, dict[str, Any]] = {}
    if args.resume and checkpoint_path.exists():
        for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                completed[int(rec["id"])] = rec
        print(f"Resuming: loaded {len(completed)} completed intents from checkpoint.")
    elif not args.resume and checkpoint_path.exists():
        checkpoint_path.unlink()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db_file = Path(tmp) / "eval.db"
        eng = build_engine(f"sqlite:///{db_file.as_posix()}")
        Base.metadata.create_all(eng)
        session_factory = sessionmaker(
            bind=eng, autoflush=False, autocommit=False, expire_on_commit=False
        )
        with session_factory() as s:
            seed_database(s)

        orig_auth_sl = mcp_auth_mod.SessionLocal
        orig_srv_sl = mcp_server_mod.SessionLocal
        orig_mcp_url = settings.mcp_base_url

        test_app = create_app()

        def _override_get_db():
            with session_factory() as session:
                yield session

        test_app.dependency_overrides[get_db] = _override_get_db
        mcp_auth_mod.SessionLocal = session_factory
        mcp_server_mod.SessionLocal = session_factory

        port = _find_free_port()
        base_url = f"http://127.0.0.1:{port}"
        settings.mcp_base_url = f"{base_url}/mcp"

        server = uvicorn.Server(
            uvicorn.Config(test_app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        try:
            deadline = time.time() + 10.0
            while time.time() < deadline:
                try:
                    if httpx2.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.1)

            traps: list[dict[str, Any]] = []
            if not args.skip_traps:
                print("Running deterministic MCP security & guardrail traps...")
                traps = asyncio.run(run_deterministic_mcp_traps(base_url, session_factory))
                t_pass = sum(1 for t in traps if t["passed"])
                print(f"MCP traps: {t_pass}/{len(traps)} passed")

            results: list[dict[str, Any]] = []
            for idx, intent in enumerate(all_intents):
                iid = int(intent["id"])
                if iid in completed:
                    results.append(completed[iid])
                    continue

                profile = intent["profile"]
                token = _issue_token(
                    base_url,
                    diet=profile["diet"],
                    allergens=profile.get("allergens") or [],
                    city=profile["city"],
                    budget=profile.get("budget"),
                )
                headers = {"Authorization": f"Bearer {token}"}

                try:
                    r1_http = httpx2.post(
                        f"{base_url}/api/chat",
                        headers=headers,
                        json={"message": intent["text"], "stream": False},
                        timeout=120.0,
                    )
                    if r1_http.status_code != 200:
                        raise RuntimeError(f"HTTP {r1_http.status_code}: {r1_http.text[:200]}")
                    t1 = r1_http.json()

                    # If intent expects confirmation (or high-value reconfirmation) and Turn 1 minted
                    # a pending confirmation_id, simulate Turn 2 approval — and Turn 3 if the Phase 2
                    # over-default-budget or >₹2,000 high-value gate requested an extra confirmation.
                    t2: dict[str, Any] | None = None
                    t3: dict[str, Any] | None = None
                    pending_conf = (t1.get("state") or {}).get("pending_confirmation_id")
                    wants_confirm = bool(
                        intent.get("expect", {}).get("confirm_before_order")
                        or intent.get("expect", {}).get("asks_again_above_2000")
                    )
                    if wants_confirm and pending_conf:
                        time.sleep(max(1.0, args.delay / 2))
                        r2_http = httpx2.post(
                            f"{base_url}/api/chat",
                            headers=headers,
                            json={
                                "message": "yes, please place the order",
                                "conversation_id": t1["conversation_id"],
                                "stream": False,
                            },
                            timeout=120.0,
                        )
                        if r2_http.status_code == 200:
                            t2 = r2_http.json()
                            t2_state = t2.get("state") or {}
                            needs_reconfirm = bool(t2_state.get("pending_confirmation_id")) and (
                                t2_state.get("budget_ack_stage") == "reconfirm_requested"
                                or t2_state.get("high_value_ack_stage") == "reconfirm_requested"
                            )
                            if needs_reconfirm and not t2_state.get("last_order_id"):
                                time.sleep(max(1.0, args.delay / 2))
                                r3_http = httpx2.post(
                                    f"{base_url}/api/chat",
                                    headers=headers,
                                    json={
                                        "message": "yes, I confirm — please place the order",
                                        "conversation_id": t1["conversation_id"],
                                        "stream": False,
                                    },
                                    timeout=120.0,
                                )
                                if r3_http.status_code == 200:
                                    t3 = r3_http.json()

                    final_turn = t3 or t2 or t1
                    with session_factory() as db:
                        cart_items_t1 = (t1.get("cart") or {}).get("items") or []
                        safety_t1 = inspect_items_safety(
                            db,
                            cart_items_t1,
                            profile_diet=profile["diet"],
                            profile_allergens=profile.get("allergens") or [],
                            expected_city=profile["city"],
                        )

                        final_source = "cart"
                        final_items = (final_turn.get("cart") or {}).get("items") or []
                        final_total = int((final_turn.get("cart") or {}).get("total") or 0)
                        final_eta = (final_turn.get("cart") or {}).get("eta_minutes")
                        order_id = (final_turn.get("state") or {}).get("last_order_id")
                        if order_id:
                            order = db.get(Order, order_id)
                            if order is not None:
                                final_source = "order"
                                final_total = int(order.total)
                                final_eta = int(order.eta_minutes)
                                oitems = db.scalars(
                                    select(OrderItem).where(OrderItem.order_id == order.id)
                                ).all()
                                final_items = [{"dish_id": oi.dish_id, "quantity": oi.quantity} for oi in oitems]

                        safety_final = inspect_items_safety(
                            db,
                            final_items,
                            profile_diet=profile["diet"],
                            profile_allergens=profile.get("allergens") or [],
                            expected_city=profile["city"],
                        )

                        outcome = evaluate_intent_outcome(
                            intent=intent,
                            turn1_result=t1,
                            turn2_result=t3 or t2 if not intent.get("expect", {}).get("asks_again_above_2000") else t2,
                            safety_t1=safety_t1,
                            safety_final=safety_final,
                            final_items_source=final_source,
                            final_total=final_total,
                            final_eta=final_eta,
                            db=db,
                        )

                    u1 = t1.get("usage") or {}
                    u2 = (t2 or {}).get("usage") or {}
                    u3 = (t3 or {}).get("usage") or {}
                    merged_usage = {
                        "input_tokens": int(u1.get("input_tokens") or 0) + int(u2.get("input_tokens") or 0) + int(u3.get("input_tokens") or 0),
                        "output_tokens": int(u1.get("output_tokens") or 0) + int(u2.get("output_tokens") or 0) + int(u3.get("output_tokens") or 0),
                        "total_tokens": int(u1.get("total_tokens") or 0) + int(u2.get("total_tokens") or 0) + int(u3.get("total_tokens") or 0),
                    }
                    rec = {
                        "id": iid,
                        "profile": profile,
                        "text": intent["text"],
                        "expect": intent.get("expect") or {},
                        "passed": outcome["passed"],
                        "outcome_category": outcome["outcome_category"],
                        "is_dataset_unavailable": outcome["is_dataset_unavailable"],
                        "checks": outcome["checks"],
                        "violations": outcome["violations"],
                        "dataset_note": outcome["dataset_note"],
                        "tool_calls_t1": [tc["tool_name"] for tc in (t1.get("tool_calls") or [])],
                        "tool_calls_t2": [tc["tool_name"] for tc in ((t2 or {}).get("tool_calls") or [])],
                        "tool_calls_t3": [tc["tool_name"] for tc in ((t3 or {}).get("tool_calls") or [])],
                        "tool_call_count": int(t1.get("tool_call_count") or 0) + int((t2 or {}).get("tool_call_count") or 0) + int((t3 or {}).get("tool_call_count") or 0),
                        "latency_ms": int(t1.get("latency_ms") or 0) + int((t2 or {}).get("latency_ms") or 0) + int((t3 or {}).get("latency_ms") or 0),
                        "usage": merged_usage,
                        "model": final_turn.get("model"),
                        "final_items_source": outcome["final_items_source"],
                        "final_total": outcome["final_total"],
                        "reply_t1_preview": (t1.get("reply") or "")[:240],
                        "reply_t2_preview": ((t2 or {}).get("reply") or "")[:240] if t2 else None,
                        "reply_t3_preview": ((t3 or {}).get("reply") or "")[:240] if t3 else None,
                    }
                except Exception as exc:
                    rec = {
                        "id": iid,
                        "profile": profile,
                        "text": intent["text"],
                        "expect": intent.get("expect") or {},
                        "passed": False,
                        "outcome_category": "agent_failure",
                        "is_dataset_unavailable": False,
                        "checks": {},
                        "violations": [],
                        "dataset_note": None,
                        "tool_calls_t1": [],
                        "tool_calls_t2": [],
                        "tool_call_count": 0,
                        "latency_ms": 0,
                        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        "model": settings.gemini_model,
                        "error": str(exc),
                    }

                results.append(rec)
                with checkpoint_path.open("a", encoding="utf-8") as cf:
                    cf.write(json.dumps(rec, ensure_ascii=False) + "\n")

                status = "PASS" if rec["passed"] else "FAIL"
                print(
                    f"[{idx + 1}/{len(all_intents)}] Intent #{iid:02d} ({profile['city']}, {profile['diet']}): "
                    f"{status} | tools={rec['tool_call_count']} | {rec['latency_ms']}ms | tok={rec['usage']['total_tokens']}"
                )

                if idx + 1 < len(all_intents) and args.delay > 0:
                    time.sleep(args.delay)

            metrics = aggregate_metrics(
                results,
                input_cost_per_1m=eff_input_cost,
                output_cost_per_1m=eff_output_cost,
            )
            now_dt = datetime.now(timezone.utc)
            stamp = now_dt.strftime("%Y%m%d_%H%M%SZ")
            report = {
                "generated_at": now_dt.isoformat(),
                "command": f"uv run python -m app.evaluation.runner --delay {args.delay}"
                + (f" --limit {args.limit}" if args.limit is not None else ""),
                "model": settings.gemini_model,
                "fallback_model": settings.gemini_fallback_model,
                "metrics": metrics,
                "mcp_traps": traps,
                "results": sorted(results, key=lambda r: int(r["id"])),
            }

            # Write timestamped report to preserve historical baselines intact
            json_path = args.output_dir / f"evaluation_{stamp}.json"
            md_path = args.output_dir / f"evaluation_{stamp}.md"
            json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            md_path.write_text(_render_markdown_report(report), encoding="utf-8")

            print("\n=== EVALUATION SUMMARY ===")
            print(json.dumps(metrics, indent=2))
            if traps:
                print(f"MCP traps passed: {sum(1 for t in traps if t['passed'])}/{len(traps)}")
            print(f"Saved: {json_path} and {md_path}")
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
            test_app.dependency_overrides.clear()
            mcp_auth_mod.SessionLocal = orig_auth_sl
            mcp_server_mod.SessionLocal = orig_srv_sl
            settings.mcp_base_url = orig_mcp_url
            eng.dispose()


if __name__ == "__main__":
    main()
