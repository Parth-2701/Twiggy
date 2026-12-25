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
from sqlalchemy.orm import Session

from app.agent.mcp_client import build_langchain_tools_from_mcp, open_mcp_session
from app.agent.prompts import build_system_prompt
from app.api.deps import serialize_user_profile
from app.config import settings
from app.database.models import AgentEvent, Conversation, User
from app.security import ensure_utc, utcnow
from app.services import cart_service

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

_BUDGET_PATTERNS = (
    re.compile(r"\b(?:under|below|max(?:imum)?|within|at\s+most|upto|up\s+to|budget(?:\s+of)?)\s*(?:rs\.?|inr|₹)?\s*(\d{2,5})\b", re.IGNORECASE),
    re.compile(r"(?:rs\.?|inr|₹)\s*(\d{2,5})\s*(?:ke\s+andar|max|maximum|or\s+less)\b", re.IGNORECASE),
)
_ETA_PATTERN = re.compile(r"\b(?:in|under|within|max(?:imum)?)\s*(\d{1,3})\s*(?:min|mins|minute|minutes)\b", re.IGNORECASE)
_SPICE_HIGH_PATTERN = re.compile(r"\b(?:spicy|teekha|hot|fiery)\b", re.IGNORECASE)
_JAIN_PATTERN = re.compile(r"\bjain\b", re.IGNORECASE)


def classify_user_reply(text: str) -> str:
    """Deterministically classify a user reply as 'affirmative', 'negative', or 'ambiguous'."""
    raw = (text or "").strip().lower()
    if not raw:
        return "ambiguous"
    if "?" in raw:
        return "ambiguous"

    cleaned = re.sub(r"[^\w\s']", " ", raw)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "ambiguous"

    # Negative / edit intent always wins over embedded affirmatives ("yes, wait, make it two")
    for marker in _NEGATIVE_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", cleaned):
            return "negative"

    if cleaned in _EXACT_AFFIRMATIVES:
        return "affirmative"

    # Explicit confirmation prefix with short harmless tail (e.g. "yes please place my order")
    if re.match(
        r"^(?:yes|yeah|yep|confirm(?:ed)?)\s+(?:please\s+)?(?:place|confirm|proceed|go ahead|book|order)(?:\s+(?:the|my|this))?(?:\s+order)?$",
        cleaned,
    ):
        return "affirmative"

    return "ambiguous"


def _extract_constraints(text: str, existing_meta: dict[str, Any]) -> dict[str, Any]:
    """Extract and preserve explicit request constraints across multi-turn edits."""
    updated = dict(existing_meta)
    for pat in _BUDGET_PATTERNS:
        m = pat.search(text or "")
        if m:
            val = int(m.group(1))
            if val > 0:
                updated["active_budget"] = val
            break
    eta_m = _ETA_PATTERN.search(text or "")
    if eta_m:
        val = int(eta_m.group(1))
        if val > 0:
            updated["max_eta"] = val
    if _SPICE_HIGH_PATTERN.search(text or ""):
        updated["min_spice"] = 3
    if _JAIN_PATTERN.search(text or ""):
        updated["jain_only"] = True
    return updated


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
    """Persist clean human/assistant text turns only.

    Raw tool_calls and ToolMessage JSON blobs stay inside the active LangGraph turn
    (and in agent_events for audit/UI traces). Dropping them between turns prevents
    Gemini 400 function-call turn-order errors when history is trimmed and cuts
    repeated input-token usage significantly on the free tier.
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
    trimmed = out[-MAX_HISTORY_MESSAGES:]
    while trimmed and trimmed[0]["role"] != "human":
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


def build_default_llm(model_name: str | None = None) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=model_name or settings.gemini_model,
        google_api_key=settings.gemini_api_key,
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


def _update_conv_state_from_turn(
    conv_state: dict[str, Any],
    trace: list[dict[str, Any]],
    user_text: str,
    reply_text: str,
    *,
    reply_class: str,
    prior_pending_conf: str | None,
    prior_hv_stage: str,
) -> dict[str, Any]:
    state = dict(conv_state)
    preview_called_this_turn = False
    cart_mutated_this_turn = False
    order_placed = False
    cleared_cart = False
    hv_stage = state.get("high_value_ack_stage", "none")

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
            hv_stage = "warned" if state["pending_requires_hv"] else "none"
        elif tname in ("add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"):
            cart_mutated_this_turn = True
            if tname == "clear_cart":
                cleared_cart = True
                state.pop("active_budget", None)
            if not preview_called_this_turn:
                state["pending_confirmation_id"] = None
                state["pending_total"] = None
                state["pending_expires_at"] = None
                state["pending_requires_hv"] = False
                hv_stage = "none"
        elif tname == "acknowledge_high_value_order" and out.get("high_value_acknowledged"):
            hv_stage = "acknowledged"
        elif tname == "place_order" and out.get("order_id"):
            order_placed = True
            state["last_order_id"] = out["order_id"]
            state["pending_confirmation_id"] = None
            state["pending_total"] = None
            state["pending_expires_at"] = None
            state["pending_requires_hv"] = False
            state.pop("active_budget", None)
            state.pop("max_eta", None)
            state.pop("min_spice", None)
            state.pop("jain_only", None)
            hv_stage = "none"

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
        hv_stage = "none"
    # First affirmative after high-value warning advances stage to 'reconfirm_requested'
    elif (
        reply_class == "affirmative"
        and not preview_called_this_turn
        and not order_placed
        and not cleared_cart
        and prior_hv_stage == "warned"
        and state.get("pending_confirmation_id") == prior_pending_conf
        and prior_pending_conf
    ):
        hv_stage = "reconfirm_requested"

    state["high_value_ack_stage"] = hv_stage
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
    on_conversation: Callable[[str], None] | None = None,
    on_token: Callable[[str], None] | None = None,
    on_tool_start: Callable[[str, dict[str, Any]], None] | None = None,
    on_tool_end: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one multi-step Genie turn exclusively via the authenticated remote /mcp server."""
    if llm is None and not settings.gemini_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured. Add a free-tier Google AI Studio key to .env."
        )

    conv = get_or_create_conversation(db, user, conversation_id)
    if on_conversation is not None:
        on_conversation(conv.id)
    stored = dict(conv.state or {})
    history = _deserialize_messages(stored.get("messages") or [])
    prior_meta = dict(stored.get("meta") or {})
    meta = _extract_constraints(message, prior_meta)
    user_profile = serialize_user_profile(db, user)

    reply_class = classify_user_reply(message)
    prior_pending_conf: str | None = prior_meta.get("pending_confirmation_id")
    prior_pending_expires: str | None = prior_meta.get("pending_expires_at")
    prior_pending_hv: bool = bool(prior_meta.get("pending_requires_hv"))
    prior_hv_stage: str = prior_meta.get("high_value_ack_stage", "none")

    target_mcp_url = mcp_url or settings.mcp_base_url
    trace: list[dict[str, Any]] = []
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    model_used = settings.gemini_model
    start_time = time.perf_counter()

    system_msg = SystemMessage(content=build_system_prompt(user_profile, meta))
    human_msg = HumanMessage(content=message.strip())

    # Deterministic per-turn flags for the execution-layer approval gate
    turn_flags = {
        "preview_called": False,
        "cart_mutated": False,
        "hv_acked": False,
    }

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
        tools_by_name = {t.name: t for t in tools}

        primary_llm = llm if llm is not None else build_default_llm(settings.gemini_model)
        primary_bound = primary_llm.bind_tools(tools)

        fallback_bound = None
        if (
            llm is None
            and settings.gemini_fallback_model
            and settings.gemini_fallback_model != settings.gemini_model
        ):
            fallback_bound = build_default_llm(settings.gemini_fallback_model).bind_tools(tools)

        async def agent_node(state: GenieState) -> dict[str, Any]:
            nonlocal model_used
            resp, used = await _invoke_with_retry(
                primary_bound,
                fallback_bound,
                [system_msg, *state["messages"]],
                on_token=on_token,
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
            if prior_pending_hv and not (turn_flags["hv_acked"] or prior_hv_stage == "acknowledged"):
                return _make_blocked_result(
                    tname,
                    "HIGH_VALUE_ACK_REQUIRED",
                    "High-value order (>₹2,000) requires second explicit confirmation and acknowledge_high_value_order first.",
                )
            return None

        async def run_tools_node(state: GenieState) -> dict[str, Any]:
            last = state["messages"][-1]
            tool_messages: list[ToolMessage] = []
            for tc in getattr(last, "tool_calls", []) or []:
                tname = tc["name"]
                targs = dict(tc.get("args") or {})
                tc_id = tc.get("id") or tname

                blocked = _check_gate(tname, targs)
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

                # Propagate active request constraints deterministically into cart mutations
                if tname in ("add_to_cart", "update_cart_item") and meta.get("active_budget"):
                    ab = int(meta["active_budget"])
                    supplied = targs.get("max_total")
                    targs["max_total"] = min(int(supplied), ab) if supplied is not None else ab
                if tname == "add_to_cart" and meta.get("jain_only"):
                    targs["jain_only"] = True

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
            {"messages": [*history, human_msg], "tool_steps": 0}
        )

    final_messages: list[BaseMessage] = final_state["messages"]
    last_ai = next(
        (m for m in reversed(final_messages) if isinstance(m, AIMessage)),
        AIMessage(content="I could not generate a response right now. Please try again."),
    )
    reply_text = _message_to_text(last_ai).strip()
    if not reply_text:
        reply_text = "Done! Please check your cart or order details."

    new_meta = _update_conv_state_from_turn(
        meta,
        trace,
        message,
        reply_text,
        reply_class=reply_class,
        prior_pending_conf=prior_pending_conf,
        prior_hv_stage=prior_hv_stage,
    )
    conv.state = {
        "messages": _serialize_messages(final_messages),
        "meta": new_meta,
    }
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
    current_cart = cart_service.view_cart(db, user)

    return {
        "conversation_id": conv.id,
        "reply": reply_text,
        "tool_calls": trace,
        "tool_call_count": len(trace),
        "cart": current_cart,
        "state": new_meta,
        "model": model_used,
        "usage": usage_totals,
        "latency_ms": latency_ms,
    }
