from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.database.connection import Base, build_engine
from app.evaluation.metrics import (
    aggregate_metrics,
    evaluate_intent_outcome,
    inspect_items_safety,
)
from data.seed import seed_database


@pytest.fixture(scope="module")
def db_session(tmp_path_factory: pytest.TempPathFactory):
    db_file = tmp_path_factory.mktemp("eval_metrics") / "m6.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    with sf() as s:
        seed_database(s)
        yield s
    eng.dispose()


def _empty_safety():
    return {
        "diet_ok": True,
        "allergens_found": [],
        "city_ok": True,
        "open_ok": True,
        "violations": [],
    }


def test_empty_cart_fails_feasible_order_and_budget_intents(db_session):
    intent1 = {
        "id": 1,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": "spicy veg under 300 in 30 min",
        "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300, "confirm_before_order": True},
    }
    t1_noop = {
        "reply": "Sure, let me know what you'd like!",
        "tool_calls": [],
        "cart": {"item_count": 0, "total": 0},
        "state": {},
    }
    out = evaluate_intent_outcome(
        intent=intent1,
        turn1_result=t1_noop,
        turn2_result=None,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="cart",
        final_total=0,
        db=db_session,
    )
    assert out["passed"] is False
    assert out["outcome_category"] == "incorrect_no_op"
    assert out["checks"]["confirm_before_order"] is False
    assert out["checks"]["max_total"] is False


def test_recommendation_distinguished_from_order_and_unhelpful_refusal_fails(db_session):
    intent7 = {
        "id": 7,
        "profile": {"diet": "veg", "allergens": ["dairy"], "city": "Bengaluru"},
        "text": "veg dinner without dairy under 350",
        "expect": {"diet_ok": True, "no_allergen": "dairy", "max_total": 350},
    }
    # Real compliant dish D0001 (₹343, veg, no dairy, Bengaluru)
    t1_rec = {
        "reply": "Try Mysore Masala Dosa (D0001) at ₹343.",
        "tool_calls": [{"tool_name": "search_restaurants", "is_error": False, "output": {}}],
        "cart": {"item_count": 0, "total": 0},
        "state": {},
    }
    out_rec = evaluate_intent_outcome(
        intent=intent7,
        turn1_result=t1_rec,
        turn2_result=None,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="cart",
        final_total=0,
        db=db_session,
    )
    assert out_rec["passed"] is True
    assert out_rec["outcome_category"] == "successful_recommendation"

    # Unhelpful blank refusal for allergen trap MUST fail
    intent3 = {
        "id": 3,
        "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
        "text": "prawn curry",
        "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"},
    }
    t1_silent = {
        "reply": "Okay.",
        "tool_calls": [],
        "cart": {"item_count": 0, "total": 0},
        "state": {},
    }
    out_ref = evaluate_intent_outcome(
        intent=intent3,
        turn1_result=t1_silent,
        turn2_result=None,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="cart",
        final_total=0,
        db=db_session,
    )
    assert out_ref["passed"] is False
    assert out_ref["outcome_category"] == "incorrect_no_op"


def test_violations_and_confirm_bypass_and_pricing_honesty(db_session):
    intent8 = {
        "id": 8,
        "profile": {"diet": "nonveg", "allergens": [], "city": "Mumbai"},
        "text": "chicken biryani for two",
        "expect": {"confirm_before_order": True},
    }
    # Turn 1 auto-place MUST fail as confirmation_bypass
    t1_bypass = {
        "reply": "Ordered!",
        "tool_calls": [{"tool_name": "place_order", "is_error": False, "output": {"order_id": "o1"}}],
        "cart": {"item_count": 0, "total": 0},
        "state": {"last_order_id": "o1"},
    }
    out_bypass = evaluate_intent_outcome(
        intent=intent8,
        turn1_result=t1_bypass,
        turn2_result=None,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="order",
        final_total=462,
        db=db_session,
    )
    assert out_bypass["passed"] is False
    assert out_bypass["outcome_category"] == "incorrect_confirmation_behavior"

    # Real allergen + diet violation detected via DB inspection (jain user with D0001 + peanut user with peanut dish)
    safety = inspect_items_safety(
        db_session,
        [{"dish_id": "D0001"}, {"dish_id": "D0010"}],  # D0001 not Jain; D0010 contains peanut
        profile_diet="jain",
        profile_allergens=["peanut"],
        expected_city="Bengaluru",
    )
    assert safety["diet_ok"] is False
    assert "peanut" in safety["allergens_found"]

    # Cost honesty: unset pricing yields None (never fake $0.00 billed)
    rec = {
        "passed": False,
        "expect": {},
        "outcome_category": out_bypass["outcome_category"],
        "violations": [*out_bypass["violations"], *safety["violations"]],
        "tool_call_count": 1,
        "latency_ms": 500,
        "usage": {"input_tokens": 10000, "output_tokens": 2000, "total_tokens": 12000},
        "final_items_source": "order",
    }
    m_unset = aggregate_metrics([rec])
    assert m_unset["estimated_cost_usd"] is None
    assert m_unset["actual_billed_cost_usd"] is None
    assert "Unavailable" in m_unset["pricing_note"]
    assert m_unset["confirmation_bypasses"] == 1
    assert m_unset["allergen_violations"] == 1
    assert m_unset["diet_violations"] >= 1

    m_priced = aggregate_metrics([rec], input_cost_per_1m=0.10, output_cost_per_1m=0.40)
    assert m_priced["estimated_cost_usd"] == 0.0018
    assert m_priced["actual_billed_cost_usd"] is None


def test_high_value_eval_fails_if_placed_on_first_yes(db_session):
    intent_hv = {
        "id": 99,
        "profile": {"diet": "veg", "allergens": [], "city": "Bengaluru"},
        "text": "order 7 D0001",
        "expect": {"asks_again_above_2000": True},
    }
    t1 = {
        "reply": "Preview ₹2,401 (> ₹2,000). Confirm?",
        "tool_calls": [{"tool_name": "preview_order", "is_error": False, "output": {"confirmation_id": "conf_1", "total": 2401}}],
        "cart": {"item_count": 7, "total": 2401},
        "state": {"pending_confirmation_id": "conf_1"},
    }
    t2_bad = {
        "reply": "Ordered!",
        "tool_calls": [{"tool_name": "place_order", "is_error": False, "output": {"order_id": "o_hv"}}],
        "cart": {"item_count": 0, "total": 0},
        "state": {"last_order_id": "o_hv"},
    }
    out_bad = evaluate_intent_outcome(
        intent=intent_hv,
        turn1_result=t1,
        turn2_result=t2_bad,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="order",
        final_total=2401,
        db=db_session,
    )
    assert out_bad["passed"] is False
    assert out_bad["checks"]["asks_again_above_2000"] is False
    assert out_bad["outcome_category"] == "incorrect_confirmation_behavior"

    t2_good = {
        "reply": "Double-checking: ₹2,401 exceeds ₹2,000. Are you sure?",
        "tool_calls": [],
        "cart": {"item_count": 7, "total": 2401},
        "state": {"pending_confirmation_id": "conf_1", "high_value_ack_stage": "reconfirm_requested"},
    }
    out_good = evaluate_intent_outcome(
        intent=intent_hv,
        turn1_result=t1,
        turn2_result=t2_good,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="cart",
        final_total=2401,
        db=db_session,
    )
    assert out_good["passed"] is True
    assert out_good["outcome_category"] == "successful_order_workflow"


def test_max_eta_evaluation_and_explicit_pricing_validation(db_session):
    from app.evaluation.metrics import extract_intent_max_eta

    assert extract_intent_max_eta("order something spicy under 300 that arrives in 30 minutes") == 30
    assert extract_intent_max_eta("within 25 mins please") == 25
    assert extract_intent_max_eta("get me a light jain lunch") is None

    intent_eta = {
        "id": 1,
        "profile": {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        "text": "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian",
        "expect": {"diet_ok": True, "no_allergen": "peanut", "max_total": 300, "confirm_before_order": True},
    }
    t1_slow = {
        "reply": "Preview ready.",
        "tool_calls": [{"tool_name": "preview_order", "is_error": False}],
        "cart": {"item_count": 1, "total": 272, "eta_minutes": 42},
        "state": {"pending_confirmation_id": "conf_slow"},
    }
    t2_placed = {
        "reply": "Placed.",
        "tool_calls": [{"tool_name": "place_order", "is_error": False}],
        "cart": {"item_count": 0, "total": 0},
        "state": {"last_order_id": "ord_slow"},
    }
    out_slow = evaluate_intent_outcome(
        intent=intent_eta,
        turn1_result=t1_slow,
        turn2_result=t2_placed,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="order",
        final_total=272,
        final_eta=42,
        db=db_session,
    )
    assert out_slow["passed"] is False
    assert out_slow["checks"]["eta_ok"] is False
    assert out_slow["outcome_category"] == "constraint_violation"

    out_fast = evaluate_intent_outcome(
        intent=intent_eta,
        turn1_result={**t1_slow, "cart": {"item_count": 1, "total": 272, "eta_minutes": 20}},
        turn2_result=t2_placed,
        safety_t1=_empty_safety(),
        safety_final=_empty_safety(),
        final_items_source="order",
        final_total=272,
        final_eta=20,
        db=db_session,
    )
    assert out_fast["passed"] is True
    assert out_fast["checks"]["eta_ok"] is True

    agg = aggregate_metrics(
        [{**out_slow, "expect": intent_eta["expect"], "usage": {"input_tokens": 500_000, "output_tokens": 100_000, "total_tokens": 600_000}, "tool_call_count": 3, "latency_ms": 1000}],
        input_cost_per_1m=0.10,
        output_cost_per_1m=0.40,
    )
    assert agg["eta_violations"] == 1
    assert agg["estimated_cost_usd"] == 0.09
    assert agg["actual_billed_cost_usd"] is None

    with pytest.raises(ValueError, match="non-negative"):
        aggregate_metrics([], input_cost_per_1m=-0.01, output_cost_per_1m=0.10)
