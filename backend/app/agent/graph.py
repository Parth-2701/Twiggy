from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime
from typing import Annotated, Any, Callable, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent.mcp_client import build_langchain_tools_from_mcp, open_mcp_session
from app.agent.prompts import build_system_prompt
from app.api.deps import serialize_user_profile
from app.config import settings
from app.database.models import AgentEvent, Cart, CartItem, Conversation, Dish, Restaurant, User
from app.security import ensure_utc, utcnow
from app.services import ai_key_service, cart_service, memory_service, order_service
from app.services.catalog_service import get_user_delivery_location
from app.services.eta_service import calculate_eta
from app.services.policy_engine import (
    _ALLERGEN_SYNONYMS,
    PolicyError,
    get_allergen_violations,
    is_diet_allowed,
)

MAX_TOOL_ITERATIONS = 8
MAX_HISTORY_MESSAGES = 24
HIGH_VALUE_THRESHOLD = settings.high_value_order_threshold

_NEGATIVE_MARKERS = (
    "no",
    "nope",
    "nah",
    "cancel",
    "stop",
    "wait",
    "hold on",
    "don't",
    "dont",
    "do not",
    "not yet",
    "never mind",
    "nevermind",
    "swap",
    "change",
    "instead",
    "actually",
    "modify",
    "update",
    "remove",
    "edit",
    "make it",
    "different",
    "later",
    "maybe",
    "not sure",
    "think",
    "nahi",
    "mat",
)

_EXACT_AFFIRMATIVES = {
    "yes",
    "yes please",
    "yes confirm",
    "yes go ahead",
    "yes proceed",
    "yes place it",
    "yes place order",
    "yes place the order",
    "yes book it",
    "yes order it",
    "yes definitely",
    "yes i confirm",
    "yes i am sure",
    "yes im sure",
    "yes sure",
    "yeah",
    "yeah please",
    "yep",
    "yup",
    "sure",
    "sure place it",
    "sure go ahead",
    "confirm",
    "confirmed",
    "go ahead",
    "proceed",
    "place it",
    "place order",
    "place the order",
    "please place the order",
    "please place it",
    "approve",
    "approved",
    "book it",
    "order it",
    "i confirm",
    "ok",
    "okay",
    "ok confirm",
    "okay confirm",
    "ok place it",
    "okay place it",
    "ok place the order",
    "okay place the order",
    "ok go ahead",
    "okay go ahead",
}

_NON_BUDGET_UNIT_WORDS = (
    # Time
    "min|mins|minute|minutes|hr|hrs|hour|hours|h|sec|secs|second|seconds|s|"
    "day|days|week|weeks|wk|wks|month|months|mo|year|years|yr|yrs|"
    # Distance / location
    "km|kms|kilometer|kilometers|kilometre|kilometres|m|meter|meters|metre|metres|"
    "cm|mm|mile|miles|mi|yard|yards|yd|yds|foot|feet|ft|block|blocks|stop|stops|street|streets|"
    # People / headcount
    "people|persons?|pax|guests?|members?|friends?|folks|adults?|kids?|children|"
    "students?|employees?|workers?|coworkers?|colleagues?|teammates?|headcount|"
    # Counts / servings / packaging
    "plates?|items?|dishes?|pieces?|pcs|servings?|portions?|boxes?|orders?|"
    "packs?|packets?|cups?|bowls?|glasses?|bottles?|cans?|trays?|tables?|seats?|"
    "units?|qty|quantities|combos?|times?|x|"
    # Nutrition / weight / volume
    "cal|cals|kcal|calorie|calories|carb|carbs|protein|fat|sodium|sugar|"
    "g|gm|gms|gram|grams|kg|kgs|mg|ml|l|liter|liters|litre|litres|oz|lb|lbs|"
    # Ratings / spice / misc scales
    "star|stars|rating|ratings|review|reviews|vote|votes|spice|level|levels|"
    "degree|degrees|percent|pct"
)
_RANGE_COMPARATOR = (
    r"(?:under|below|max(?:imum)?|within|at\s+most|upto|up\s+to|"
    r"less\s+than|not?\s+more\s+than)"
)
_BUDGET_COMPARATOR = rf"(?:{_RANGE_COMPARATOR}|budget(?:\s*(?:is|of|to|:|-))?)"
_CURRENCY_PREFIX = r"(?:rs\.?|inr|₹)"
_CURRENCY_SUFFIX = r"(?:rs\.?|inr|rupees?|bucks|₹|\/-)"
_AMOUNT_CURRENCY = r"(\d{1,3}(?:,\d{3})+|\d{1,6})"
_AMOUNT_BARE = r"(\d{1,3}(?:,\d{3})+|\d{2,5})"
_NON_BUDGET_SUFFIX = (
    rf"(?!\d|[:.,]\d|"
    rf"(?:\s*(?:-|–|—|to)\s*\d+)?\s*(?:%|°|(?:{_NON_BUDGET_UNIT_WORDS})\b))"
)
# Safe continuations after a bare comparator number (e.g. "under 300", "under 300, spicy",
# "under 300 for lunch", "under 300 in 30 mins"). Intentionally excludes arbitrary food/count
# nouns like "samosas", "biryani", "dosas", "people", "km", "mins" so the LLM resolves those.
_BARE_BUDGET_FOLLOW = (
    r"(?:"
    r"$|[,.;!?)\]\"'/](?!\d)|"
    r"\s+(?:and|or|but|that|which|who|where|when|while|in|for|from|with|without|"
    r"near|at|to|by|on|of|only|please|pls|plz|total|max|maximum|approx|approximately|"
    r"around|delivered|delivery|deliver|arriving|arrives|arrive|ready|"
    r"veg|vegetarian|nonveg|non-veg|jain|egg|eggetarian|"
    r"spicy|teekha|mild|sweet|savory|savoury|hot|cold|healthy|light|heavy|"
    r"fast|quick|tasty|good|nice|great|best|option|options|"
    r"something|anything|food|lunch|dinner|breakfast|brunch|"
    r"ka|ki|ke|mein|me|tak|wala|wali|wale)\b"
    r")"
)

_BUDGET_EXPLICIT_PATTERNS = (
    # e.g. "under ₹300", "budget of Rs. 500", "max INR 1,200"
    re.compile(rf"\b{_BUDGET_COMPARATOR}\s*{_CURRENCY_PREFIX}\s*{_AMOUNT_CURRENCY}(?!\d|[:.,]\d)", re.IGNORECASE),
    # e.g. "under 300 rs", "within 500 rupees", "up to 250/-"
    re.compile(rf"\b{_BUDGET_COMPARATOR}\s*{_AMOUNT_CURRENCY}\s*{_CURRENCY_SUFFIX}(?![a-zA-Z0-9])", re.IGNORECASE),
    # e.g. "₹300 ke andar", "Rs. 300 max", "₹500 or less"
    re.compile(rf"{_CURRENCY_PREFIX}\s*{_AMOUNT_CURRENCY}\s*(?:ke\s+andar|max(?:imum)?|or\s+less|only)\b", re.IGNORECASE),
    # e.g. "300 rs ke andar", "500 rupees max", "250/- or less"
    re.compile(rf"\b{_AMOUNT_CURRENCY}\s*{_CURRENCY_SUFFIX}\s*(?:ke\s+andar|max(?:imum)?|or\s+less|only)\b", re.IGNORECASE),
    # e.g. "budget 300", "budget is 400", "budget to 800", "budget of 500" (still rejects units like "budget 30 mins")
    re.compile(rf"\bbudget(?:\s*(?:is|of|to|:|-))?\s*{_AMOUNT_CURRENCY}{_NON_BUDGET_SUFFIX}", re.IGNORECASE),
)
_BUDGET_HINGLISH_PATTERNS = (
    # e.g. "300 ke andar spicy veg" (rejects "30 min ke andar")
    re.compile(rf"\b{_AMOUNT_BARE}{_NON_BUDGET_SUFFIX}\s*(?:ke\s+andar)\b", re.IGNORECASE),
)
_BUDGET_BARE_PATTERNS = (
    # e.g. "under 300", "within 250 please", "under 300 in 30 mins" (skips "up to 12 samosas", "under 300 samosas")
    re.compile(rf"\b{_RANGE_COMPARATOR}\s*{_AMOUNT_BARE}{_NON_BUDGET_SUFFIX}(?={_BARE_BUDGET_FOLLOW})", re.IGNORECASE),
    # e.g. "300 or less" (rejects "30 min or less", "30 samosas or less")
    re.compile(rf"\b{_AMOUNT_BARE}{_NON_BUDGET_SUFFIX}\s+or\s+less\b", re.IGNORECASE),
)
_ETA_PATTERN = re.compile(
    r"\b(?:"
    r"(?:in|under|below|within|max(?:imum)?|at\s+most|upto|up\s+to|less\s+than|not?\s+more\s+than|eta(?:\s*(?:is|of|under|within|:|-))?)"
    r"\s*(?:\d{1,3}\s*(?:-|–|—|to)\s*)?(\d{1,3})\s*(?:min|mins|minute|minutes)"
    r"|(?:\d{1,3}\s*(?:-|–|—|to)\s*)?(\d{1,3})\s*(?:min|mins|minute|minutes)\s+(?:ke\s+andar|or\s+less|max(?:imum)?)"
    r")\b",
    re.IGNORECASE,
)
_JAIN_HIGH_PATTERN = re.compile(r"(?<!not\s)(?<!non\s)(?<!non-)\bjain\b", re.IGNORECASE)
_NON_JAIN_SWITCH_PATTERN = re.compile(
    r"\b(?:not\s+jain|non[\s-]?jain|regular\s+veg|normal\s+veg|no\s+longer\s+jain)\b",
    re.IGNORECASE,
)
# Match explicit vegetarian / meat-free declarations — NOT excluding one single meat
# (e.g. "no chicken, get mutton" or "without chicken, give me fish").
_VEG_HIGH_PATTERN = re.compile(
    r"\b(?:"
    r"(?:i\s*(?:am|'m)\s+(?:a\s+)?|strictly\s+|only\s+|pure\s+|just\s+|want\s+)?"
    r"(?<!non[\s-])(?<!not\s)(?<!not\sa\s)veg(?:etarian)?"
    r"|(?:no|without)\s+(?:non[\s-]?veg(?:etarian)?|meat)"
    r")\b",
    re.IGNORECASE,
)
_VEG_NEGATED_PATTERN = re.compile(
    r"\b(?:not\s+(?:a\s+)?veg(?:etarian)?|no\s+longer\s+veg(?:etarian)?|non[\s-]?veg(?:etarian)?)\b",
    re.IGNORECASE,
)
_NONVEG_TERM_PATTERN = re.compile(
    r"\b(?:chicken|mutton|lamb|fish|prawn|prawns|shrimp|crab|seafood|beef|pork|meat|keema|kebab|non[\s-]?veg(?:etarian)?)\b"
    r"(?!\s*[-_]?(?:free|allergy|intolerant|intolerance))",
    re.IGNORECASE,
)
_EGG_TERM_PATTERN = re.compile(
    r"\b(?:egg|eggs|omelette|omelet|bhurji|eggetarian)\b"
    r"(?!\s*[-_]?(?:free|allergy|intolerant|intolerance)|less)",
    re.IGNORECASE,
)
_NEGATION_PREFIX_RE = re.compile(
    r"\b(?:no|not|without|avoid|skip|remove|exclude|minus|except|drop|"
    r"allergic\s+to|allergy\s+(?:to|for|with)|intolerant\s+to|sensitive\s+to|"
    r"don'?t|do\s+not|can'?t|cannot|won'?t|never|nahi|bina|mat)\b"
    r"(?:\s+(?:want|eat|have|add|put|include|give|get|order|use|like|bring|"
    r"any|some|the|a|an|my|me|us|dish|dishes|items?)){0,4}\s*$",
    re.IGNORECASE,
)


def _has_positive_term(
    text: str,
    pattern: re.Pattern[str],
    blocked_spans: list[tuple[int, int]] | None = None,
) -> bool:
    """Return True if pattern matches at least once without a negation prefix or allergen-restriction span."""
    for m in pattern.finditer(text or ""):
        if blocked_spans and any(not (m.end() <= s or m.start() >= e) for s, e in blocked_spans):
            continue
        prefix = text[max(0, m.start() - 60) : m.start()]
        if _NEGATION_PREFIX_RE.search(prefix):
            continue
        return True
    return False
_ALLERGEN_TERM_ALT = "|".join(
    re.escape(k).replace(r"\ ", r"[\s_-]+")
    for k in sorted(_ALLERGEN_SYNONYMS.keys(), key=len, reverse=True)
)
_ALLERGEN_LIST_SEP = (
    r"(?:\s*,\s*(?:(?:and|or|aur)(?:\s+also|\s+even)?|as\s+well\s+as|along\s+with|plus)\s+"
    r"|\s*(?:(?:and|or|aur)(?:\s+also|\s+even)?|as\s+well\s+as|along\s+with|plus|,|/|&|\+)\s*)"
)
_ALLERGEN_ITEM_PREFIX = r"(?:(?:no|not|without|also|any|some|all|even)\s+){0,2}"
_ALLERGEN_LIST_EXPR = (
    rf"(?:{_ALLERGEN_TERM_ALT})"
    rf"(?:{_ALLERGEN_LIST_SEP}{_ALLERGEN_ITEM_PREFIX}(?:{_ALLERGEN_TERM_ALT}))*"
)
_CHAT_ALLERGEN_PATTERN = re.compile(
    rf"\b(?:"
    rf"(?:allergic\s+to|allergy\s+(?:to|for|with)|intoleran(?:t|ce)\s+to|sensitive\s+to|"
    rf"avoid|skip|exclude|remove|no|without|bina|bin|free\s+(?:of|from)|"
    rf"can'?t\s+(?:eat|have)|cannot\s+(?:eat|have)|"
    rf"don'?t\s+(?:eat|have|want|add|put|include|use)|do\s+not\s+(?:eat|have|want|add|put|include|use))"
    rf"\s+(?:any\s+)?(?P<list>{_ALLERGEN_LIST_EXPR})"
    rf"|(?P<suff>{_ALLERGEN_LIST_EXPR})(?:[\s_-]+(?:free|allergy|intolerant|intolerance)"
    rf"|\s+(?:se|ki|ka)\s+(?:allergy|intolerance)(?:\s+hai)?"
    rf"|\s+(?:bhi\s+)?(?:nahi|nahin|nhi)(?:\s+(?:chahiye|chahie|lena|khana|khata|khati|"
    rf"kha\s+sakt[aei]|dalna|daalna|dalo|daalo|rakhna|chalega|hona\s+chahiye))?"
    rf"|\s+mat(?:\s+(?:daalna|dalna|dalo|daalo|add\s+karo|add\s+karna|rakhna|dena|lena|include\s+karo))?"
    rf"|\s+(?:avoid\s+karo|hata\s+do))"
    rf")\b",
    re.IGNORECASE,
)
_ALLERGEN_SINGLE_TERM_RE = re.compile(rf"\b(?:{_ALLERGEN_TERM_ALT})\b", re.IGNORECASE)
_ALLERGY_QUESTION_RE = re.compile(
    r"\b(?:allerg(?:y|ies|ic)|intoleran(?:t|ce)|food\s+restrictions?|dietary\s+restrictions?|"
    r"ingredients?\s+to\s+avoid)\b",
    re.IGNORECASE,
)
_FOLLOWUP_NON_ALLERGY_RE = re.compile(
    r"\b(?:no\s+allerg(?:y|ies)|not\s+allergic|none|nothing|koi\s+nahi|"
    r"add|order|buy|get\s+me|show|search|find|give\s+me|"
    r"love|like|want|prefer|fine\s+with|ok(?:ay)?\s+with|keep)\b",
    re.IGNORECASE,
)


def _extract_chat_allergens_with_spans(
    text: str,
    *,
    prev_ai_message: str = "",
) -> tuple[list[str], list[tuple[int, int]]]:
    """Extract canonical allergen restrictions and their character spans from chat."""
    raw = text or ""
    found: set[str] = set()
    spans: list[tuple[int, int]] = []
    for match in _CHAT_ALLERGEN_PATTERN.finditer(raw):
        group_name = "list" if match.group("list") is not None else "suff"
        chunk = match.group(group_name) or ""
        g_start = match.start(group_name)
        for tm in _ALLERGEN_SINGLE_TERM_RE.finditer(chunk):
            key = " ".join(tm.group(0).lower().replace("_", " ").replace("-", " ").split())
            mapped = _ALLERGEN_SYNONYMS.get(key)
            if mapped:
                found.update(mapped)
                spans.append((g_start + tm.start(), g_start + tm.end()))

    # Handle bare allergy answers (e.g. "Peanuts and also shellfish") directly
    # following an assistant question about allergies/restrictions.
    if (
        prev_ai_message
        and "?" in prev_ai_message
        and _ALLERGY_QUESTION_RE.search(prev_ai_message)
        and not _FOLLOWUP_NON_ALLERGY_RE.search(raw)
    ):
        for tm in _ALLERGEN_SINGLE_TERM_RE.finditer(raw):
            key = " ".join(tm.group(0).lower().replace("_", " ").replace("-", " ").split())
            mapped = _ALLERGEN_SYNONYMS.get(key)
            if mapped:
                found.update(mapped)
                spans.append((tm.start(), tm.end()))

    return sorted(found), spans


def _extract_chat_allergens(text: str, *, prev_ai_message: str = "") -> list[str]:
    """Extract canonical allergen restrictions explicitly negated/avoided in chat."""
    allergens, _ = _extract_chat_allergens_with_spans(text, prev_ai_message=prev_ai_message)
    return allergens


_HARMLESS_NO_IDIOMS = (
    "no problem",
    "no problems",
    "no worries",
    "no issue",
    "no issues",
    "no doubt",
    "no hesitation",
    "no objection",
    "no objections",
)

_AFFIRMATIVE_SOLO = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "alright",
    "confirm",
    "confirmed",
    "proceed",
    "approve",
    "approved",
    "definitely",
    "absolutely",
    "of course",
    "go ahead",
    "place it",
    "place order",
    "place the order",
    "book it",
    "order it",
    "do it",
    "i confirm",
    "haan",
    "haa",
    "han",
    "ha",
    "haanji",
    "haan ji",
    "hanji",
    "ji haan",
    "bilkul",
    "kar do",
    "kardo",
    "kar de",
    "karde",
}

_AFFIRMATIVE_ACTION_RE = re.compile(
    r"\b(?:place|confirm|confirmed|proceed|go\s+ahead|book|order|approve|approved|"
    r"do\s+it|send\s+it|lock\s+it\s+in|kar\s+do|kardo|kar\s+de|karde|kar\s+dijiye|"
    r"bhej\s+do|manga\s+lo)\b",
    re.IGNORECASE,
)
_AFFIRMATIVE_ALLOWED_FILLER_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|ok|okay|alright|fine|great|perfect|awesome|cool|nice|"
    r"sounds|looks|good|all|definitely|absolutely|totally|really|of|course|please|pls|plz|"
    r"i|i'm|im|am|we|let's|lets|confirm|confirmed|place|proceed|go|ahead|with|and|then|"
    r"book|order|approve|approved|do|send|lock|in|it|this|that|the|my|for|me|now|right|"
    r"just|to|you|haan|haa|han|ha|ji|haanji|hanji|bilkul|chalo|thik|theek|sahi|"
    r"hai|kar|kardo|de|karde|dijiye|bhej|manga|lo|bhai|yaar|boss)+$",
    re.IGNORECASE,
)


def classify_user_reply(text: str) -> str:
    """Deterministically classify a user reply as 'affirmative', 'negative', or 'ambiguous'.

    Strips harmless idioms ('no problem', 'no worries', 'no issue') before checking
    negative/edit markers and accepts natural English and Hinglish confirmation phrases
    (e.g. 'confirm the order', 'yes go ahead and place it', 'haan kar do',
    'no problem, go ahead'). Questions and uncertain/edit replies fail closed.
    """
    raw = (text or "").strip().lower()
    if not raw or "?" in raw:
        return "ambiguous"

    cleaned = re.sub(r"[^\w\s']", " ", raw)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "ambiguous"

    # Strip harmless "no <idiom>" phrases so "no problem, go ahead" is not read as a refusal.
    without_idioms = cleaned
    for idiom in _HARMLESS_NO_IDIOMS:
        without_idioms = re.sub(rf"\b{re.escape(idiom)}\b", " ", without_idioms)
    without_idioms = " ".join(without_idioms.split())

    # Genuine negative / edit intent always wins ("yes, wait, make it two", "no, edit the order").
    for marker in _NEGATIVE_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", without_idioms):
            return "negative"

    if cleaned in _AFFIRMATIVE_SOLO or without_idioms in _AFFIRMATIVE_SOLO:
        return "affirmative"

    if cleaned in _EXACT_AFFIRMATIVES or without_idioms in _EXACT_AFFIRMATIVES:
        return "affirmative"

    # Accept natural English/Hinglish confirmation sentences (<= 12 words, explicit
    # action verb, and every word is a known harmless confirmation/filler word).
    tokens = without_idioms.split()
    if (
        tokens
        and len(tokens) <= 12
        and _AFFIRMATIVE_ACTION_RE.search(without_idioms)
        and all(_AFFIRMATIVE_ALLOWED_FILLER_RE.match(tok) for tok in tokens)
    ):
        return "affirmative"

    return "ambiguous"


def _parse_positive_int(raw: str) -> int | None:
    try:
        val = int(raw.replace(",", ""))
        return val if val > 0 else None
    except ValueError:
        return None


def _get_min_dish_price(db: Session) -> int | None:
    """Fetch the lowest live dish price from the catalog (no hardcoded magic floor)."""
    val = db.scalar(select(func.min(Dish.price)))
    return int(val) if val is not None else None


def _extract_constraints(
    text: str,
    existing_meta: dict[str, Any],
    *,
    min_dish_price: int | None = None,
    prev_ai_message: str = "",
) -> dict[str, Any]:
    """Extract only high-confidence request constraints and preserve them across turns.

    Tier 1: Explicit currency (₹/Rs./INR/rupees) or explicit 'budget' keyword — always honored.
    Tier 2: Hinglish '<N> ke andar' without a non-budget unit — honored when >= min_dish_price.
    Tier 3: Bare comparator ('under 300', 'within 250 please') followed by a non-count boundary
            — honored when >= min_dish_price. Ambiguous bare noun phrases ('up to 12 samosas',
            'under 300 samosas') are intentionally left to the LLM tool call.
    """
    updated = dict(existing_meta)
    raw = text or ""

    budget_val: int | None = None
    for pat in _BUDGET_EXPLICIT_PATTERNS:
        for m in pat.finditer(raw):
            val = _parse_positive_int(m.group(1))
            if val is not None:
                budget_val = val
                break
        if budget_val is not None:
            break

    if budget_val is None:
        for pat in (*_BUDGET_HINGLISH_PATTERNS, *_BUDGET_BARE_PATTERNS):
            for m in pat.finditer(raw):
                val = _parse_positive_int(m.group(1))
                if val is not None and (min_dish_price is None or val >= min_dish_price):
                    budget_val = val
                    break
            if budget_val is not None:
                break

    if budget_val is not None:
        updated["active_budget"] = budget_val

    eta_m = _ETA_PATTERN.search(raw)
    if eta_m:
        val = _parse_positive_int(eta_m.group(1) or eta_m.group(2))
        if val is not None:
            updated["max_eta"] = val
    # Spice preference is intentionally NOT regex-extracted (not an M5 guardrail);
    # the LLM handles negations, swaps, questions, and Hinglish via tool min_spice/max_spice.
    updated.pop("min_spice", None)

    # Chat-stated allergen restrictions (strictly additive for this conversation;
    # never weakens the authenticated user's saved DB profile).
    new_allergens, allergen_spans = _extract_chat_allergens_with_spans(
        raw, prev_ai_message=prev_ai_message
    )
    if new_allergens:
        merged_allergens = set(updated.get("extra_allergens") or [])
        merged_allergens.update(new_allergens)
        updated["extra_allergens"] = sorted(merged_allergens)

    # Chat-stated diet constraints with clean unsticking when user switches back
    # (e.g. "something for my jain friend" -> "now chicken for me").
    # Note: DB profile diet is always enforced independently by the backend.
    has_nonveg_switch = _has_positive_term(raw, _NONVEG_TERM_PATTERN, blocked_spans=allergen_spans)
    has_non_jain_switch = bool(_NON_JAIN_SWITCH_PATTERN.search(raw))
    has_egg_switch = (
        _has_positive_term(raw, _EGG_TERM_PATTERN, blocked_spans=allergen_spans)
        and "egg" not in new_allergens
    )
    has_jain_req = bool(_JAIN_HIGH_PATTERN.search(raw)) and not has_non_jain_switch
    has_veg_req = bool(_VEG_HIGH_PATTERN.search(raw)) and not bool(_VEG_NEGATED_PATTERN.search(raw))

    if has_nonveg_switch:
        updated.pop("jain_only", None)
        updated.pop("veg_only", None)
    elif has_non_jain_switch:
        updated.pop("jain_only", None)
        if has_veg_req:
            updated["veg_only"] = True
    elif has_egg_switch and not has_jain_req and not has_veg_req:
        updated.pop("jain_only", None)
        updated.pop("veg_only", None)
    else:
        if has_jain_req:
            updated["jain_only"] = True
        if has_veg_req:
            updated["veg_only"] = True
    return updated


def _build_empty_reply_fallback(
    *,
    tool_steps: int,
    trace: list[dict[str, Any]],
    current_cart: dict[str, Any],
) -> str:
    """Produce an honest fallback reply when the model emits no text (never fake 'Done!')."""
    item_count = int(current_cart.get("item_count") or 0)
    total = int(current_cart.get("total") or 0)
    cart_summary = (
        f"Your cart currently has {item_count} item(s) (₹{total})."
        if item_count > 0
        else "Your cart is currently empty."
    )

    if tool_steps >= MAX_TOOL_ITERATIONS:
        last_err = next((ev for ev in reversed(trace) if ev.get("is_error")), None)
        err_msg = ""
        if last_err and isinstance(last_err.get("output"), dict):
            err_msg = str(last_err["output"].get("message") or "").strip()
        if err_msg:
            return (
                f"I hit my tool-call limit ({MAX_TOOL_ITERATIONS} steps) before finishing your request. "
                f"Last error: {err_msg} {cart_summary} Please try refining your request."
            )
        return (
            f"I hit my tool-call limit ({MAX_TOOL_ITERATIONS} steps) before finishing your request. "
            f"{cart_summary} Please try refining your request."
        )

    placed = next(
        (
            ev["output"].get("order_id")
            for ev in reversed(trace)
            if ev.get("tool_name") == "place_order"
            and not ev.get("is_error")
            and isinstance(ev.get("output"), dict)
            and ev["output"].get("order_id")
        ),
        None,
    )
    if placed:
        return f"Order {placed} has been placed. Please check your Orders panel for live updates."

    if item_count > 0:
        return f"{cart_summary} Let me know how you'd like to proceed."

    return f"I couldn't complete that request right now. {cart_summary} Please try rephrasing or giving a bit more detail."


def _is_confirmation_expired(expires_at_iso: str | None) -> bool:
    if not expires_at_iso:
        return False
    try:
        dt = datetime.fromisoformat(expires_at_iso)
        return ensure_utc(dt) < utcnow()
    except ValueError:
        return False


def _make_blocked_result(tool_name: str, code: str, message: str) -> dict[str, Any]:
    return {
        "tool_name": tool_name,
        "code": code,
        "message": message,
        "blocked_by": "agent_approval_gate",
    }


class GenieState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    tool_steps: int


def _message_to_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


def _serialize_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """Persist the FULL clean human/assistant transcript for reopening previous chats.

    Raw tool_calls and ToolMessage JSON blobs stay inside the active LangGraph turn
    (and in agent_events for audit/UI traces). LLM token usage is bounded separately
    by _window_messages_for_llm().
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, HumanMessage):
            text = _message_to_text(msg).strip()
            if text:
                out.append({"role": "human", "content": text})
        elif isinstance(msg, AIMessage) and not msg.tool_calls:
            text = _message_to_text(msg).strip()
            if text:
                out.append({"role": "ai", "content": text})
    return out


def _window_messages_for_llm(
    history: list[BaseMessage],
    limit: int = MAX_HISTORY_MESSAGES,
) -> list[BaseMessage]:
    """Return bounded recent alternating turns starting on a HumanMessage for the LLM."""
    trimmed = history[-limit:] if limit > 0 else list(history)
    while trimmed and not isinstance(trimmed[0], HumanMessage):
        trimmed.pop(0)
    return trimmed


def _deserialize_messages(raw: list[dict[str, Any]]) -> list[BaseMessage]:
    """Restore clean alternating HumanMessage/AIMessage history (safe for legacy DB rows)."""
    out: list[BaseMessage] = []
    for item in raw:
        role = item.get("role")
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if role == "human":
            if out and isinstance(out[-1], HumanMessage):
                out[-1] = HumanMessage(content=f"{out[-1].content}\n{content}")
            else:
                out.append(HumanMessage(content=content))
        elif role == "ai" and not item.get("tool_calls"):
            if not out:
                continue  # Gemini requires history to start with a user turn
            if isinstance(out[-1], AIMessage):
                out[-1] = AIMessage(content=f"{out[-1].content}\n{content}")
            else:
                out.append(AIMessage(content=content))
    return out


_SENSITIVE_KEYS = {
    "authorization",
    "bearer",
    "token",
    "access_token",
    "password",
    "password_hash",
    "api_key",
    "gemini_api_key",
    "secret",
    "jwt",
    "jwt_secret",
}


def sanitize_trace_payload(value: Any) -> Any:
    """Recursively redact sensitive fields before emitting tool traces or persisting agent_events."""
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if str(k).lower() in _SENSITIVE_KEYS else sanitize_trace_payload(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_trace_payload(item) for item in value]
    return value


def _extract_usage(response: Any) -> dict[str, int]:
    meta = getattr(response, "usage_metadata", None) or {}
    if isinstance(meta, dict):
        inp = int(meta.get("input_tokens") or 0)
        out = int(meta.get("output_tokens") or 0)
        tot = int(meta.get("total_tokens") or (inp + out))
        return {"input_tokens": inp, "output_tokens": out, "total_tokens": tot}
    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def _is_retryable_model_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        "429" in text
        or "resource_exhausted" in text
        or "rate limit" in text
        or "quota" in text
    )


def _is_model_unavailable_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "404" in text or "not_found" in text or "no longer available" in text


def build_default_llm(
    model_name: str | None = None,
    *,
    api_key: str,
) -> ChatGoogleGenerativeAI:
    cleaned = (api_key or "").strip()
    if not cleaned:
        raise ValueError("A non-empty Gemini API key is required.")
    return ChatGoogleGenerativeAI(
        model=model_name or settings.gemini_model,
        google_api_key=cleaned,
    )


def _chunk_to_ai_message(accumulated: Any) -> AIMessage:
    if isinstance(accumulated, AIMessage) and type(accumulated) is AIMessage:
        return accumulated
    content = _message_to_text(accumulated)
    tool_calls = list(getattr(accumulated, "tool_calls", None) or [])
    usage = getattr(accumulated, "usage_metadata", None)
    return AIMessage(
        content=content,
        tool_calls=tool_calls,
        usage_metadata=usage,
    )


async def _invoke_stream_once(
    bound_llm: Any,
    messages: list[BaseMessage],
    on_token: Callable[[str], None],
) -> AIMessage:
    accumulated: Any = None
    has_tool_call = False
    async for chunk in bound_llm.astream(messages):
        if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
            has_tool_call = True
        delta = _message_to_text(chunk)
        if delta and not has_tool_call:
            on_token(delta)
        accumulated = chunk if accumulated is None else accumulated + chunk
    if accumulated is None:
        return AIMessage(content="")
    return _chunk_to_ai_message(accumulated)


async def _invoke_with_retry(
    primary_bound: Any,
    fallback_bound: Any | None,
    messages: list[BaseMessage],
    max_retries: int = 3,
    on_token: Callable[[str], None] | None = None,
) -> tuple[AIMessage, str]:
    last_err: Exception | None = None
    active_model_name = settings.gemini_model

    for attempt in range(max_retries):
        emitted_any = False

        def _guarded_emit(delta: str) -> None:
            nonlocal emitted_any
            emitted_any = True
            if on_token is not None:
                on_token(delta)

        try:
            if on_token is not None and hasattr(primary_bound, "astream"):
                resp = await _invoke_stream_once(primary_bound, messages, _guarded_emit)
            else:
                resp = await primary_bound.ainvoke(messages)
            return resp, active_model_name
        except Exception as exc:
            last_err = exc
            # Never splice a retry/fallback mid-response if deltas were already streamed.
            if emitted_any:
                raise
            if _is_model_unavailable_error(exc) and fallback_bound is not None:
                if on_token is not None and hasattr(fallback_bound, "astream"):
                    resp = await _invoke_stream_once(fallback_bound, messages, on_token)
                else:
                    resp = await fallback_bound.ainvoke(messages)
                return resp, settings.gemini_fallback_model
            if not _is_retryable_model_error(exc):
                raise
            delay = (1.5 * (2**attempt)) + random.uniform(0.1, 0.5)
            await asyncio.sleep(delay)

    if fallback_bound is not None:
        if on_token is not None and hasattr(fallback_bound, "astream"):
            resp = await _invoke_stream_once(fallback_bound, messages, on_token)
        else:
            resp = await fallback_bound.ainvoke(messages)
        return resp, settings.gemini_fallback_model

    raise last_err or RuntimeError("LLM invocation failed after retries.")


def _latest_uninvalidated_preview(trace: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the last successful preview_order output not invalidated by a later mutation/order."""
    latest: dict[str, Any] | None = None
    for ev in trace:
        if ev.get("is_error"):
            continue
        tname = ev.get("tool_name")
        out = ev.get("output") or {}
        if not isinstance(out, dict):
            continue
        if tname == "preview_order" and out.get("confirmation_id"):
            latest = out
        elif tname in ("add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart", "place_order"):
            latest = None
    return latest


def _reply_shows_preview(reply_text: str, preview: dict[str, Any]) -> bool:
    """Verify the user-facing reply actually includes the authoritative cart preview details."""
    text = reply_text or ""
    lower = text.lower()
    conf_id = str(preview.get("confirmation_id") or "").strip()
    if not conf_id or conf_id not in text:
        return False
    total = preview.get("total")
    if total is not None:
        t_int = int(total)
        if str(t_int) not in text and f"{t_int:,}" not in text:
            return False
    rest = preview.get("restaurant") or {}
    rest_name = str(rest.get("name") or "").strip()
    if rest_name and rest_name.lower() not in lower:
        return False
    for item in preview.get("items") or []:
        name = str(item.get("name") or "").strip().lower()
        did = str(item.get("dish_id") or "").strip().lower()
        if not ((name and name in lower) or (did and did in lower)):
            return False
    eta = preview.get("eta_minutes")
    if eta is not None and not re.search(rf"\b{int(eta)}\b", text):
        return False
    if preview.get("requires_high_value_ack"):
        thr = int(preview.get("high_value_threshold") or settings.high_value_order_threshold)
        if str(thr) not in text and f"{thr:,}" not in text:
            return False
    if preview.get("exceeds_profile_budget") and preview.get("profile_budget") is not None:
        pb = int(preview["profile_budget"])
        if str(pb) not in text and f"{pb:,}" not in text:
            return False
    return True


def _format_preview_block(preview: dict[str, Any]) -> str:
    """Format an authoritative cart preview directly from backend preview_order output."""
    rest = preview.get("restaurant") or {}
    rest_name = rest.get("name") or rest.get("id") or "Restaurant"
    rest_id = rest.get("id")
    rest_label = f"{rest_name} (`{rest_id}`)" if rest_id else str(rest_name)

    lines = ["**Cart Preview**", f"- **Restaurant:** {rest_label}"]
    for item in preview.get("items") or []:
        algs = item.get("allergens") or []
        alg_note = (
            f"Allergens: {', '.join(algs)}"
            if algs
            else "no listed allergens; cross-contamination not guaranteed"
        )
        lines.append(
            f"- **Item:** {item.get('name')} (`{item.get('dish_id')}`) × {item.get('quantity')} "
            f"@ ₹{item.get('unit_price')} = ₹{item.get('line_total')} *({alg_note})*"
        )
    total = int(preview.get("total") or 0)
    lines.append(f"- **Total:** ₹{total:,}")
    if preview.get("eta_minutes") is not None:
        lines.append(f"- **Estimated Delivery:** {preview['eta_minutes']} min")
    addr = (preview.get("delivery_address") or {}).get("address")
    if addr:
        lines.append(f"- **Delivery Address:** {addr}")
    lines.append(f"- **Confirmation ID:** `{preview['confirmation_id']}`")
    if preview.get("profile_budget_warning"):
        lines.append(f"\n**Budget Warning:** {preview['profile_budget_warning']}")
    if preview.get("high_value_warning"):
        lines.append(f"\n**High-Value Warning:** {preview['high_value_warning']}")
    lines.append("\nWould you like to confirm and place this order?")
    return "\n".join(lines)


def _update_conv_state_from_turn(
    conv_state: dict[str, Any],
    trace: list[dict[str, Any]],
    user_text: str,
    reply_text: str,
    *,
    reply_class: str,
    prior_pending_conf: str | None,
    prior_hv_stage: str,
    prior_budget_stage: str = "none",
) -> dict[str, Any]:
    state = dict(conv_state)
    preview_called_this_turn = False
    cart_mutated_this_turn = False
    order_placed = False
    cleared_cart = False
    hv_stage = state.get("high_value_ack_stage", "none")
    budget_stage = state.get("budget_ack_stage", "none")

    for ev in trace:
        if ev.get("is_error"):
            continue
        tname = ev["tool_name"]
        out = ev.get("output") or {}
        if not isinstance(out, dict):
            continue

        if tname == "preview_order" and out.get("confirmation_id"):
            preview_called_this_turn = True
            state["pending_confirmation_id"] = out["confirmation_id"]
            state["pending_total"] = out.get("total")
            state["pending_expires_at"] = out.get("expires_at")
            state["pending_requires_hv"] = bool(out.get("requires_high_value_ack"))
            state["pending_requires_budget_reconfirm"] = bool(out.get("exceeds_profile_budget"))
            hv_stage = "warned" if state["pending_requires_hv"] else "none"
            budget_stage = "warned" if state["pending_requires_budget_reconfirm"] else "none"
        elif tname in ("add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"):
            cart_mutated_this_turn = True
            if tname == "clear_cart":
                cleared_cart = True
                state.pop("active_budget", None)
            elif out.get("active_budget") is not None:
                tool_ab = int(out["active_budget"])
                existing_ab = state.get("active_budget")
                state["active_budget"] = (
                    min(int(existing_ab), tool_ab) if existing_ab is not None else tool_ab
                )
            # Any cart mutation invalidates an earlier preview (even one earlier in this turn).
            state["pending_confirmation_id"] = None
            state["pending_total"] = None
            state["pending_expires_at"] = None
            state["pending_requires_hv"] = False
            state["pending_requires_budget_reconfirm"] = False
            hv_stage = "none"
            budget_stage = "none"
        elif tname == "acknowledge_high_value_order" and out.get("high_value_acknowledged"):
            hv_stage = "acknowledged"
        elif tname == "place_order" and out.get("order_id"):
            order_placed = True
            state["last_order_id"] = out["order_id"]
            state["pending_confirmation_id"] = None
            state["pending_total"] = None
            state["pending_expires_at"] = None
            state["pending_requires_hv"] = False
            state["pending_requires_budget_reconfirm"] = False
            state.pop("active_budget", None)
            state.pop("max_eta", None)
            state.pop("min_spice", None)
            state.pop("jain_only", None)
            state.pop("veg_only", None)
            state.pop("extra_allergens", None)
            hv_stage = "none"
            budget_stage = "none"

    # Negative reply explicitly invalidates any pending preview/approval
    if (
        reply_class == "negative"
        and not preview_called_this_turn
        and not order_placed
        and not cart_mutated_this_turn
        and prior_pending_conf
    ):
        state["pending_confirmation_id"] = None
        state["pending_total"] = None
        state["pending_expires_at"] = None
        state["pending_requires_hv"] = False
        state["pending_requires_budget_reconfirm"] = False
        hv_stage = "none"
        budget_stage = "none"
    # First affirmative after warning advances high-value and/or over-budget stage together
    # so orders that trigger both warnings never require three separate "yes" replies.
    elif (
        reply_class == "affirmative"
        and not preview_called_this_turn
        and not order_placed
        and not cleared_cart
        and state.get("pending_confirmation_id") == prior_pending_conf
        and prior_pending_conf
    ):
        if prior_hv_stage == "warned":
            hv_stage = "reconfirm_requested"
        if prior_budget_stage == "warned":
            budget_stage = "reconfirm_requested"

    # Defense-in-depth: never arm pending_confirmation_id unless the preview was shown in reply_text.
    latest_preview = _latest_uninvalidated_preview(trace)
    if (
        latest_preview is not None
        and state.get("pending_confirmation_id") == latest_preview.get("confirmation_id")
        and not _reply_shows_preview(reply_text, latest_preview)
    ):
        state["pending_confirmation_id"] = None
        state["pending_total"] = None
        state["pending_expires_at"] = None
        state["pending_requires_hv"] = False
        state["pending_requires_budget_reconfirm"] = False
        hv_stage = "none"
        budget_stage = "none"

    state["high_value_ack_stage"] = hv_stage
    state["budget_ack_stage"] = budget_stage
    if reply_text:
        state["last_reply_preview"] = reply_text[:200]
    return state


def get_or_create_conversation(
    db: Session, user: User, conversation_id: str | None = None
) -> Conversation:
    if conversation_id:
        conv = db.get(Conversation, conversation_id.strip())
        if conv is not None and conv.user_id == user.id:
            return conv
        if conv is not None and conv.user_id != user.id:
            raise PermissionError("Conversation does not belong to the authenticated user.")
    conv = Conversation(user_id=user.id, state={"messages": [], "meta": {}})
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


async def run_genie_turn(
    db: Session,
    user: User,
    *,
    message: str,
    bearer_token: str,
    conversation_id: str | None = None,
    mcp_url: str | None = None,
    llm: Any | None = None,
    gemini_api_key: str | None = None,
    on_conversation: Callable[[str], None] | None = None,
    on_token: Callable[[str], None] | None = None,
    on_tool_start: Callable[[str, dict[str, Any]], None] | None = None,
    on_tool_end: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one multi-step Genie turn exclusively via the authenticated remote /mcp server."""
    effective_key: str | None = None
    if llm is None:
        if gemini_api_key is not None:
            effective_key = gemini_api_key.strip()
            if not effective_key:
                raise PolicyError(
                    code="MISSING_API_KEY",
                    message=(
                        "No Gemini API key is configured. Add your personal key in Profile → "
                        "AI Provider Settings, or ask the administrator to configure GEMINI_API_KEY."
                    ),
                    http_status=503,
                )
        else:
            effective_key, _ = ai_key_service.resolve_effective_gemini_key(user)

    conv = get_or_create_conversation(db, user, conversation_id)
    if on_conversation is not None:
        on_conversation(conv.id)
    stored = dict(conv.state or {})
    full_history = _deserialize_messages(stored.get("messages") or [])
    llm_history = _window_messages_for_llm(full_history, MAX_HISTORY_MESSAGES)
    last_ai_text = next(
        (_message_to_text(m) for m in reversed(full_history) if isinstance(m, AIMessage)),
        "",
    )

    # Detect explicit memory-mode switch BEFORE memory extraction or retrieval
    # so the change takes effect on THIS exact request.
    mode_cmd = memory_service.detect_memory_mode_command(message)
    memory_notice: str | None = None
    mode_ack_text: str | None = None
    if mode_cmd == "thread_only":
        conv.memory_scope = "thread_only"
        effective_memory_scope = "thread_only"
        mode_ack_text = "Memory mode switched to **This chat only** — I won't use saved preferences or previous chats in this thread."
        memory_notice = "The user switched this conversation to thread_only mode. Acknowledge briefly and do not use previous chats or past orders."
    elif mode_cmd == "all_chats":
        conv.memory_scope = "all_chats"
        effective_memory_scope = "all_chats"
        mode_ack_text = "Memory mode switched to **All chats** — I can use your saved preferences and past orders again."
        memory_notice = "The user switched this conversation back to all_chats mode. Acknowledge briefly."
    elif mode_cmd == "thread_only_once":
        effective_memory_scope = "thread_only"
        mode_ack_text = "For this answer only, I'm not using memories from previous chats."
        memory_notice = "For THIS answer only, do not use memories from previous chats or past orders; the saved conversation mode is unchanged."
    else:
        effective_memory_scope = (
            conv.memory_scope if conv.memory_scope in memory_service.VALID_MEMORY_SCOPES else "all_chats"
        )

    allow_cross_chat = effective_memory_scope == "all_chats"
    if allow_cross_chat:
        memory_service.upsert_extracted_memories(
            db, user, message, source_conversation_id=conv.id
        )
        memory_context = memory_service.build_memory_context(
            db, user, query=message, allow_cross_chat=True
        )
    else:
        memory_context = ""

    # Auto-generate title deterministically from first user message (never overwrites custom title)
    if not conv.title_is_custom and (not conv.title or conv.title == "New chat"):
        conv.title = memory_service.generate_conversation_title(message)

    # Persist scope/title/extracted memories BEFORE MCP calls & db.expire_all() so
    # an identity-map refresh after tool execution can never revert uncommitted changes.
    conv.updated_at = utcnow()
    db.commit()

    prior_meta = dict(stored.get("meta") or {})
    prior_active_budget = prior_meta.get("active_budget")
    meta = _extract_constraints(
        message,
        prior_meta,
        min_dish_price=_get_min_dish_price(db),
        prev_ai_message=last_ai_text,
    )
    new_active_budget = meta.get("active_budget")
    budget_update_note: str | None = None
    if (
        new_active_budget is not None
        and prior_active_budget is not None
        and int(new_active_budget) != int(prior_active_budget)
    ):
        # Only trusted HumanMessage parsing may raise/change carts.active_budget here.
        # Direct MCP/REST add_to_cart & update_cart_item remain strictly non-loosening,
        # and the >₹2,000 high-value confirmation gate is untouched.
        try:
            cart_service.set_cart_budget(db, user, int(new_active_budget))
            budget_update_note = (
                f"Active request budget updated from ₹{int(prior_active_budget)} "
                f"to ₹{int(new_active_budget)} based on the user's explicit message. "
                "Briefly inform the user of this budget update in your reply."
            )
        except PolicyError:
            meta["active_budget"] = int(prior_active_budget)
            budget_update_note = (
                f"The user requested lowering the budget from ₹{int(prior_active_budget)} "
                f"to ₹{int(new_active_budget)}, which is below the current cart total. "
                f"The active budget remains ₹{int(prior_active_budget)} until items are removed or adjusted."
            )
    elif new_active_budget is not None and prior_active_budget is None:
        existing_cart = cart_service.get_or_create_active_cart(db, user)
        if (
            existing_cart.active_budget is not None
            and int(existing_cart.active_budget) != int(new_active_budget)
        ):
            old_b = int(existing_cart.active_budget)
            try:
                cart_service.set_cart_budget(db, user, int(new_active_budget))
                budget_update_note = (
                    f"Active request budget updated from ₹{old_b} "
                    f"to ₹{int(new_active_budget)} based on the user's explicit message. "
                    "Briefly inform the user of this budget update in your reply."
                )
            except PolicyError:
                meta["active_budget"] = old_b
                budget_update_note = (
                    f"The user requested lowering the budget from ₹{old_b} "
                    f"to ₹{int(new_active_budget)}, which is below the current cart total. "
                    f"The active budget remains ₹{old_b} until items are removed or adjusted."
                )

    user_profile = serialize_user_profile(db, user)

    reply_class = classify_user_reply(message)
    prior_pending_conf: str | None = prior_meta.get("pending_confirmation_id")
    prior_pending_expires: str | None = prior_meta.get("pending_expires_at")
    prior_pending_hv: bool = bool(prior_meta.get("pending_requires_hv"))
    prior_hv_stage: str = prior_meta.get("high_value_ack_stage", "none")
    prior_pending_budget_reconfirm: bool = bool(prior_meta.get("pending_requires_budget_reconfirm"))
    prior_budget_stage: str = prior_meta.get("budget_ack_stage", "none")

    target_mcp_url = mcp_url or settings.mcp_base_url
    trace: list[dict[str, Any]] = []
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    model_used = settings.gemini_model
    start_time = time.perf_counter()

    system_msg = SystemMessage(
        content=build_system_prompt(
            user_profile,
            meta,
            budget_update_note=budget_update_note,
            memory_context=memory_context,
            memory_scope=effective_memory_scope,
            memory_notice=memory_notice,
        )
    )
    human_msg = HumanMessage(content=message.strip())

    # Deterministic per-turn flags for the execution-layer approval gate
    turn_flags = {
        "preview_called": False,
        "cart_mutated": False,
        "hv_acked": False,
        "budget_acked": False,
    }

    # Track whether any token delta was actually streamed so an appended preview block
    # is only streamed live when deltas already started (otherwise chat.py emits the full reply once).
    emitted_any_token = False

    def _tracked_on_token(delta: str) -> None:
        nonlocal emitted_any_token
        if delta:
            emitted_any_token = True
            if on_token is not None:
                on_token(delta)

    effective_on_token = _tracked_on_token if on_token is not None else None

    cm = await open_mcp_session(target_mcp_url, bearer_token)
    async with cm as session:
        listed = await session.list_tools()
        tools = build_langchain_tools_from_mcp(
            session,
            listed.tools,
            trace=trace,
            on_tool_start=lambda n, a: on_tool_start(n, sanitize_trace_payload(a)) if on_tool_start else None,
            on_tool_end=lambda rec: on_tool_end(
                {
                    **rec,
                    "input": sanitize_trace_payload(rec.get("input")),
                    "output": sanitize_trace_payload(rec.get("output")),
                }
            ) if on_tool_end else None,
        )
        # In thread_only mode (or thread_only_once), hide get_past_preferences from Genie
        # while keeping the external /mcp server and its schema completely unchanged.
        agent_tools = (
            tools
            if allow_cross_chat
            else [t for t in tools if t.name != "get_past_preferences"]
        )
        tools_by_name = {t.name: t for t in agent_tools}

        if llm is not None:
            primary_llm = llm
        else:
            assert effective_key is not None
            primary_llm = build_default_llm(settings.gemini_model, api_key=effective_key)
        primary_bound = primary_llm.bind_tools(agent_tools)

        fallback_bound = None
        if (
            llm is None
            and settings.gemini_fallback_model
            and settings.gemini_fallback_model != settings.gemini_model
        ):
            assert effective_key is not None
            fallback_bound = build_default_llm(
                settings.gemini_fallback_model,
                api_key=effective_key,
            ).bind_tools(agent_tools)

        async def agent_node(state: GenieState) -> dict[str, Any]:
            nonlocal model_used
            resp, used = await _invoke_with_retry(
                primary_bound,
                fallback_bound,
                [system_msg, *state["messages"]],
                on_token=effective_on_token,
            )
            model_used = used
            u = _extract_usage(resp)
            usage_totals["input_tokens"] += u["input_tokens"]
            usage_totals["output_tokens"] += u["output_tokens"]
            usage_totals["total_tokens"] += u["total_tokens"]
            return {"messages": [resp], "tool_steps": state["tool_steps"]}

        def route_after_agent(state: GenieState) -> str:
            last = state["messages"][-1]
            if (
                isinstance(last, AIMessage)
                and last.tool_calls
                and state["tool_steps"] < MAX_TOOL_ITERATIONS
            ):
                return "tools"
            return END

        def _check_gate(tname: str, args: dict[str, Any]) -> dict[str, Any] | None:
            if tname not in ("place_order", "acknowledge_high_value_order"):
                return None

            supplied_conf = str(args.get("confirmation_id") or "").strip()
            if not prior_pending_conf:
                return _make_blocked_result(
                    tname,
                    "APPROVAL_REQUIRED",
                    "No pending preview exists from a previous turn. Show preview_order and wait for explicit user approval first.",
                )
            if turn_flags["preview_called"] or turn_flags["cart_mutated"]:
                return _make_blocked_result(
                    tname,
                    "APPROVAL_REQUIRED",
                    "The cart or preview changed in this turn. Present the fresh preview and wait for explicit user approval in the next turn.",
                )
            if supplied_conf != prior_pending_conf:
                return _make_blocked_result(
                    tname,
                    "INVALID_CONFIRMATION",
                    "Confirmation ID does not match the pending preview shown to the user.",
                )
            if _is_confirmation_expired(prior_pending_expires):
                return _make_blocked_result(
                    tname,
                    "CONFIRMATION_EXPIRED",
                    "The pending preview has expired. Preview the order again and obtain fresh approval.",
                )
            if reply_class != "affirmative":
                return _make_blocked_result(
                    tname,
                    "APPROVAL_REQUIRED",
                    f"User reply was classified as '{reply_class}', not an unambiguous affirmative approval.",
                )
            if tname == "acknowledge_high_value_order":
                if not prior_pending_hv:
                    return _make_blocked_result(
                        tname,
                        "HIGH_VALUE_ACK_NOT_REQUIRED",
                        "This order does not exceed the high-value threshold.",
                    )
                if prior_hv_stage != "reconfirm_requested":
                    return _make_blocked_result(
                        tname,
                        "HIGH_VALUE_RECONFIRM_REQUIRED",
                        "Orders above ₹2,000 require asking the user a second time before acknowledging and placing.",
                    )
                return None

            # tname == "place_order"
            if prior_pending_budget_reconfirm and prior_budget_stage != "reconfirm_requested":
                return _make_blocked_result(
                    tname,
                    "BUDGET_RECONFIRM_REQUIRED",
                    "This order exceeds your default profile budget. Ask the user to confirm once more before placing the order.",
                )
            if prior_pending_hv and not (
                turn_flags["hv_acked"]
                or prior_hv_stage in ("reconfirm_requested", "acknowledged")
            ):
                return _make_blocked_result(
                    tname,
                    "HIGH_VALUE_ACK_REQUIRED",
                    "High-value order (>₹2,000) requires a second explicit user confirmation before placing.",
                )
            return None

        def _check_chat_safety_guard(tname: str, args: dict[str, Any]) -> dict[str, Any] | None:
            extra_algs = list(meta.get("extra_allergens") or [])
            chat_veg_only = bool(meta.get("veg_only"))
            chat_jain_only = bool(meta.get("jain_only"))
            chat_max_eta = int(meta["max_eta"]) if meta.get("max_eta") else None
            if not (extra_algs or chat_veg_only or chat_jain_only or chat_max_eta):
                return None

            def _eta_for_prep_and_rest(prep_minutes: int, restaurant_id: str) -> int | None:
                rest = db.get(Restaurant, restaurant_id)
                if rest is None:
                    return None
                _, user_lat, user_lng = get_user_delivery_location(db, user)
                _, _, eta_min = calculate_eta(prep_minutes, rest.lat, rest.lng, user_lat, user_lng)
                return eta_min

            def _dish_violation(dish: Dish) -> tuple[str, str] | None:
                if extra_algs:
                    bad = get_allergen_violations(dish, extra_algs)
                    if bad:
                        return (
                            "ALLERGEN_VIOLATION",
                            f"Cannot proceed with {dish.name} ({dish.id}): contains chat-restricted allergen(s) {', '.join(bad)}.",
                        )
                if chat_jain_only and not is_diet_allowed(dish, user.diet, jain_only=True):
                    return (
                        "DIET_VIOLATION",
                        f"Cannot proceed with {dish.name} ({dish.id}): violates your Jain-only chat preference (veg_type={dish.veg_type}, jain_friendly={bool(dish.jain_friendly)}).",
                    )
                if chat_veg_only and not is_diet_allowed(dish, "veg"):
                    return (
                        "DIET_VIOLATION",
                        f"Cannot proceed with {dish.name} ({dish.id}): violates your vegetarian chat preference (veg_type={dish.veg_type}).",
                    )
                if chat_max_eta is not None:
                    dish_eta = _eta_for_prep_and_rest(dish.prep_minutes, dish.restaurant_id)
                    if dish_eta is not None and dish_eta > chat_max_eta:
                        return (
                            "ETA_EXCEEDED",
                            f"Cannot proceed with {dish.name} ({dish.id}): estimated delivery time {dish_eta} min exceeds your {chat_max_eta}-minute limit.",
                        )
                return None

            if tname == "add_to_cart":
                did = str(args.get("dish_id") or "").strip().upper()
                dish = db.get(Dish, did) if did else None
                if dish is not None:
                    viol = _dish_violation(dish)
                    if viol is not None:
                        return {
                            "tool_name": tname,
                            "code": viol[0],
                            "message": viol[1],
                            "blocked_by": "agent_chat_guard",
                        }
            elif tname in ("preview_order", "place_order"):
                db.expire_all()
                cart = db.scalars(
                    select(Cart).where(Cart.user_id == user.id, Cart.status == "ACTIVE")
                ).first()
                if cart is not None:
                    c_items = db.scalars(select(CartItem).where(CartItem.cart_id == cart.id)).all()
                    for ci in c_items:
                        dish = db.get(Dish, ci.dish_id)
                        if dish is None:
                            continue
                        viol = _dish_violation(dish)
                        if viol is not None:
                            return {
                                "tool_name": tname,
                                "code": viol[0],
                                "message": f"{viol[1]} Remove or swap it before checking out.",
                                "blocked_by": "agent_chat_guard",
                            }
            return None

        async def run_tools_node(state: GenieState) -> dict[str, Any]:
            last = state["messages"][-1]
            tool_messages: list[ToolMessage] = []
            for tc in getattr(last, "tool_calls", []) or []:
                tname = tc["name"]
                targs = dict(tc.get("args") or {})
                tc_id = tc.get("id") or tname

                blocked = _check_gate(tname, targs) or _check_chat_safety_guard(tname, targs)
                if blocked is not None:
                    record = {
                        "tool_name": tname,
                        "input": targs,
                        "output": blocked,
                        "latency_ms": 0,
                        "is_error": True,
                    }
                    trace.append(record)
                    if on_tool_start:
                        on_tool_start(tname, targs)
                    if on_tool_end:
                        on_tool_end(record)
                    tool_messages.append(
                        ToolMessage(
                            content=json.dumps(blocked, ensure_ascii=False),
                            tool_call_id=tc_id,
                            name=tname,
                        )
                    )
                    continue

                # Propagate active request constraints deterministically into tool calls
                if tname in ("add_to_cart", "update_cart_item") and meta.get("active_budget"):
                    ab = int(meta["active_budget"])
                    supplied = targs.get("max_total")
                    targs["max_total"] = min(int(supplied), ab) if supplied is not None else ab
                if tname in ("search_restaurants", "get_menu", "add_to_cart") and meta.get("jain_only"):
                    targs["jain_only"] = True
                if tname in ("search_restaurants", "get_menu") and meta.get("veg_only"):
                    targs["veg_only"] = True
                if tname in ("search_restaurants", "get_menu", "get_past_preferences") and meta.get("max_eta"):
                    me = int(meta["max_eta"])
                    supplied_eta = targs.get("max_eta")
                    targs["max_eta"] = min(int(supplied_eta), me) if supplied_eta is not None else me

                tool_obj = tools_by_name.get(tname)
                if tool_obj is None:
                    err_payload = {"code": "UNKNOWN_TOOL", "message": f"Tool '{tname}' is unavailable."}
                    tool_messages.append(
                        ToolMessage(
                            content=json.dumps(err_payload),
                            tool_call_id=tc_id,
                            name=tname,
                        )
                    )
                    continue

                # Trusted Turn-3 human confirmation for high-value (>₹2,000) and/or
                # over-default-budget orders: external MCP clients cannot self-approve
                # these orders. Only this server-side path (after deterministic affirmative
                # + reconfirm_requested) may record acknowledgement before MCP place_order.
                needs_hv_ack = (
                    prior_pending_hv
                    and prior_hv_stage == "reconfirm_requested"
                    and reply_class == "affirmative"
                    and not turn_flags["hv_acked"]
                )
                needs_budget_ack = (
                    prior_pending_budget_reconfirm
                    and prior_budget_stage == "reconfirm_requested"
                    and reply_class == "affirmative"
                    and not turn_flags["budget_acked"]
                )
                if tname == "place_order" and (needs_hv_ack or needs_budget_ack):
                    try:
                        order_service.acknowledge_high_value_order(
                            db, user, str(targs.get("confirmation_id") or "")
                        )
                        if needs_hv_ack:
                            turn_flags["hv_acked"] = True
                        if needs_budget_ack:
                            turn_flags["budget_acked"] = True
                    except PolicyError as exc:
                        err_payload = {"code": exc.code, "message": exc.message, "details": exc.details}
                        record = {
                            "tool_name": tname,
                            "input": targs,
                            "output": err_payload,
                            "latency_ms": 0,
                            "is_error": True,
                        }
                        trace.append(record)
                        if on_tool_start:
                            on_tool_start(tname, targs)
                        if on_tool_end:
                            on_tool_end(record)
                        tool_messages.append(
                            ToolMessage(
                                content=json.dumps(err_payload, ensure_ascii=False),
                                tool_call_id=tc_id,
                                name=tname,
                            )
                        )
                        continue

                before_len = len(trace)
                raw_out = await tool_obj.ainvoke(targs)
                ev = trace[-1] if len(trace) > before_len else None
                if ev and not ev.get("is_error"):
                    if tname == "preview_order":
                        turn_flags["preview_called"] = True
                    elif tname in ("add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"):
                        turn_flags["cart_mutated"] = True
                    elif tname == "acknowledge_high_value_order":
                        turn_flags["hv_acked"] = True
                tool_messages.append(
                    ToolMessage(
                        content=str(raw_out),
                        tool_call_id=tc_id,
                        name=tname,
                    )
                )

            return {"messages": tool_messages, "tool_steps": state["tool_steps"] + 1}

        builder = StateGraph(GenieState)
        builder.add_node("agent", agent_node)
        builder.add_node("tools", run_tools_node)
        builder.add_edge(START, "agent")
        builder.add_conditional_edges("agent", route_after_agent, {"tools": "tools", END: END})
        builder.add_edge("tools", "agent")
        graph = builder.compile()

        final_state = await graph.ainvoke(
            {"messages": [*llm_history, human_msg], "tool_steps": 0}
        )

    # Refresh identity map so mutations committed by the MCP server session
    # (e.g. carts.active_budget) are reflected even with expire_on_commit=False.
    db.expire_all()
    current_cart = cart_service.view_cart(db, user)

    final_messages: list[BaseMessage] = final_state["messages"]
    last_ai = next(
        (m for m in reversed(final_messages) if isinstance(m, AIMessage)),
        AIMessage(content="I could not generate a response right now. Please try again."),
    )
    reply_text = _message_to_text(last_ai).strip()
    if not reply_text:
        reply_text = _build_empty_reply_fallback(
            tool_steps=int(final_state.get("tool_steps") or 0),
            trace=trace,
            current_cart=current_cart,
        )

    # Guarantee explicit memory-mode switch acknowledgement is always visible
    if mode_ack_text and mode_ack_text.lower()[:24] not in reply_text.lower():
        reply_text = f"{mode_ack_text}\n\n{reply_text}" if reply_text else mode_ack_text

    # Guarantee M4: whenever an uninvalidated preview_order ran this turn, ensure the
    # authoritative backend preview is actually displayed in reply_text before arming approval.
    latest_preview = _latest_uninvalidated_preview(trace)
    preview_appended = False
    if latest_preview is not None and not _reply_shows_preview(reply_text, latest_preview):
        suffix = "\n\n" + _format_preview_block(latest_preview)
        reply_text = f"{reply_text}{suffix}" if reply_text else _format_preview_block(latest_preview)
        preview_appended = True
        if emitted_any_token and on_token is not None:
            on_token(suffix)

    new_meta = _update_conv_state_from_turn(
        meta,
        trace,
        message,
        reply_text,
        reply_class=reply_class,
        prior_pending_conf=prior_pending_conf,
        prior_hv_stage=prior_hv_stage,
        prior_budget_stage=prior_budget_stage,
    )
    new_meta["memory_scope"] = conv.memory_scope

    # Persist FULL clean transcript (older turns before LLM window + current turn's new messages)
    prior_serialized = _serialize_messages(full_history)
    turn_serialized = _serialize_messages([human_msg, AIMessage(content=reply_text)])
    serialized_messages = [*prior_serialized, *turn_serialized]
    conv.state = {
        "messages": serialized_messages,
        "meta": new_meta,
    }
    conv.updated_at = utcnow()
    for ev in trace:
        db.add(
            AgentEvent(
                conversation_id=conv.id,
                user_id=user.id,
                tool_name=ev["tool_name"],
                input_payload=sanitize_trace_payload(ev["input"]),
                output_payload=sanitize_trace_payload(ev["output"]),
                latency_ms=ev["latency_ms"],
                is_error=ev["is_error"],
            )
        )
    db.commit()

    latency_ms = int((time.perf_counter() - start_time) * 1000)

    return {
        "conversation_id": conv.id,
        "title": conv.title,
        "memory_scope": conv.memory_scope,
        "effective_memory_scope": effective_memory_scope,
        "reply": reply_text,
        "tool_calls": trace,
        "tool_call_count": len(trace),
        "cart": current_cart,
        "state": new_meta,
        "model": model_used,
        "usage": usage_totals,
        "latency_ms": latency_ms,
    }
