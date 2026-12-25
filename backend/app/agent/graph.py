from __future__ import annotations

import asyncio
import json
import random
import time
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
from langgraph.prebuilt import ToolNode
from sqlalchemy.orm import Session

from app.agent.mcp_client import build_langchain_tools_from_mcp, open_mcp_session
from app.agent.prompts import build_system_prompt
from app.api.deps import serialize_user_profile
from app.config import settings
from app.database.models import AgentEvent, Conversation, User
from app.services import cart_service

MAX_TOOL_ITERATIONS = 8
MAX_HISTORY_MESSAGES = 24
HIGH_VALUE_THRESHOLD = settings.high_value_order_threshold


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


async def _invoke_with_retry(
    primary_bound: Any,
    fallback_bound: Any | None,
    messages: list[BaseMessage],
    max_retries: int = 3,
) -> tuple[AIMessage, str]:
    last_err: Exception | None = None
    active_model_name = settings.gemini_model

    for attempt in range(max_retries):
        try:
            resp = await primary_bound.ainvoke(messages)
            return resp, active_model_name
        except Exception as exc:
            last_err = exc
            if _is_model_unavailable_error(exc) and fallback_bound is not None:
                resp = await fallback_bound.ainvoke(messages)
                return resp, settings.gemini_fallback_model
            if not _is_retryable_model_error(exc):
                raise
            delay = (1.5 * (2**attempt)) + random.uniform(0.1, 0.5)
            await asyncio.sleep(delay)

    if fallback_bound is not None:
        resp = await fallback_bound.ainvoke(messages)
        return resp, settings.gemini_fallback_model

    raise last_err or RuntimeError("LLM invocation failed after retries.")


def _update_conv_state_from_turn(
    conv_state: dict[str, Any],
    trace: list[dict[str, Any]],
    user_text: str,
    reply_text: str,
) -> dict[str, Any]:
    state = dict(conv_state)
    preview_called_this_turn = False
    order_placed = False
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
            if out.get("requires_high_value_ack"):
                hv_stage = "warned"
            else:
                hv_stage = "none"
        elif tname in ("add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"):
            # Cart changed -> any old preview confirmation is now stale
            if not preview_called_this_turn:
                state["pending_confirmation_id"] = None
                state["pending_total"] = None
                hv_stage = "none"
        elif tname == "acknowledge_high_value_order":
            hv_stage = "acknowledged"
        elif tname == "place_order" and out.get("order_id"):
            order_placed = True
            state["last_order_id"] = out["order_id"]
            state["pending_confirmation_id"] = None
            state["pending_total"] = None
            hv_stage = "none"

    # Advance high-value reconfirmation stage cleanly when user replies "yes" once after warning
    if (
        not preview_called_this_turn
        and not order_placed
        and hv_stage == "warned"
        and state.get("pending_confirmation_id")
    ):
        lower = user_text.strip().lower()
        affirmatives = ("yes", "yeah", "yep", "ok", "okay", "sure", "confirm", "haan", "ha", "go ahead", "place it")
        if any(tok in lower for tok in affirmatives):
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
    on_tool_start: Callable[[str, dict[str, Any]], None] | None = None,
    on_tool_end: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one multi-step Genie turn exclusively via the authenticated remote /mcp server."""
    if llm is None and not settings.gemini_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured. Add a free-tier Google AI Studio key to .env."
        )

    conv = get_or_create_conversation(db, user, conversation_id)
    stored = dict(conv.state or {})
    history = _deserialize_messages(stored.get("messages") or [])
    meta = dict(stored.get("meta") or {})
    user_profile = serialize_user_profile(db, user)

    target_mcp_url = mcp_url or settings.mcp_base_url
    trace: list[dict[str, Any]] = []
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    model_used = settings.gemini_model
    start_time = time.perf_counter()

    system_msg = SystemMessage(content=build_system_prompt(user_profile, meta))
    human_msg = HumanMessage(content=message.strip())

    cm = await open_mcp_session(target_mcp_url, bearer_token)
    async with cm as session:
        listed = await session.list_tools()
        tools = build_langchain_tools_from_mcp(
            session,
            listed.tools,
            trace=trace,
            on_tool_start=on_tool_start,
            on_tool_end=on_tool_end,
        )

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

        tool_node = ToolNode(tools)

        async def run_tools_node(state: GenieState) -> dict[str, Any]:
            result = await tool_node.ainvoke(state)
            return {"messages": result["messages"], "tool_steps": state["tool_steps"] + 1}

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

    new_meta = _update_conv_state_from_turn(meta, trace, message, reply_text)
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
                input_payload=ev["input"],
                output_payload=ev["output"],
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
