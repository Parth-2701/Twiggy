from __future__ import annotations

import json
import time
from typing import Any, Callable

import httpx2
from langchain_core.tools import StructuredTool
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field, create_model

_TYPE_MAP: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list[Any],
    "object": dict[str, Any],
}


def _resolve_field_type(schema: dict[str, Any]) -> tuple[Any, bool]:
    """Return (python_type, is_nullable) from a JSON Schema property."""
    if "anyOf" in schema:
        non_null = [s for s in schema["anyOf"] if s.get("type") != "null"]
        has_null = len(non_null) < len(schema["anyOf"])
        if len(non_null) == 1:
            inner, _ = _resolve_field_type(non_null[0])
            return (inner | None if has_null else inner), has_null
    json_type = schema.get("type")
    if isinstance(json_type, list):
        has_null = "null" in json_type
        types = [t for t in json_type if t != "null"]
        base = _TYPE_MAP.get(types[0], Any) if types else Any
        return (base | None if has_null else base), has_null
    return _TYPE_MAP.get(json_type, Any), False


def _json_schema_to_pydantic(tool_name: str, input_schema: dict[str, Any] | None) -> type[BaseModel]:
    """Build a lightweight typed Pydantic model from an MCP tool's JSON Schema."""
    schema = input_schema or {}
    properties: dict[str, Any] = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fields: dict[str, Any] = {}

    for prop_name, prop_schema in properties.items():
        py_type, nullable = _resolve_field_type(prop_schema)
        description = prop_schema.get("description")
        if prop_name in required and "default" not in prop_schema:
            fields[prop_name] = (py_type, Field(..., description=description))
        else:
            default = prop_schema.get("default", None)
            if default is None and not nullable:
                py_type = py_type | None
            fields[prop_name] = (py_type, Field(default=default, description=description))

    model_name = "".join(part.capitalize() for part in tool_name.split("_")) + "Args"
    return create_model(model_name, **fields)


def _extract_tool_output(result: Any) -> tuple[Any, bool]:
    is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None
    )
    if structured is not None and not is_error:
        return structured, False

    texts: list[str] = []
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text is not None:
            texts.append(text)
    raw = "\n".join(texts).strip()
    if raw:
        try:
            return json.loads(raw), is_error
        except json.JSONDecodeError:
            # MCP SDK v2 may prefix ToolError text with "Error executing tool <name>: {json}"
            brace_idx = raw.find("{")
            if brace_idx != -1:
                try:
                    return json.loads(raw[brace_idx:]), is_error
                except json.JSONDecodeError:
                    pass
            return {"text": raw}, is_error
    return {}, is_error


def build_langchain_tools_from_mcp(
    session: ClientSession,
    mcp_tools: list[Any],
    *,
    trace: list[dict[str, Any]],
    on_tool_start: Callable[[str, dict[str, Any]], None] | None = None,
    on_tool_end: Callable[[dict[str, Any]], None] | None = None,
) -> list[StructuredTool]:
    """Wrap live MCP tools discovered via list_tools() as LangChain StructuredTools."""
    wrapped: list[StructuredTool] = []

    for tool_def in mcp_tools:
        name = tool_def.name
        description = tool_def.description or f"Twiggy MCP tool {name}"
        schema = getattr(tool_def, "input_schema", None) or getattr(tool_def, "inputSchema", None)
        args_model = _json_schema_to_pydantic(name, schema)

        def _make_coro(tool_name: str):
            async def _invoke(**kwargs: Any) -> str:
                # Strip None optional params so server defaults apply cleanly
                clean_args = {k: v for k, v in kwargs.items() if v is not None}
                if on_tool_start:
                    on_tool_start(tool_name, clean_args)
                start = time.perf_counter()
                try:
                    result = await session.call_tool(tool_name, clean_args)
                    payload, is_error = _extract_tool_output(result)
                except Exception as exc:
                    payload = {"code": "MCP_CALL_ERROR", "message": str(exc)}
                    is_error = True
                latency_ms = int((time.perf_counter() - start) * 1000)

                record = {
                    "tool_name": tool_name,
                    "input": clean_args,
                    "output": payload,
                    "latency_ms": latency_ms,
                    "is_error": is_error,
                }
                trace.append(record)
                if on_tool_end:
                    on_tool_end(record)
                return json.dumps(payload, ensure_ascii=False)

            return _invoke

        wrapped.append(
            StructuredTool.from_function(
                coroutine=_make_coro(name),
                name=name,
                description=description,
                args_schema=args_model,
            )
        )

    return wrapped


async def open_mcp_session(mcp_url: str, bearer_token: str, *, timeout: float = 30.0):
    """Async context manager yielding an initialized MCP ClientSession over Streamable HTTP."""
    headers = {"Authorization": f"Bearer {bearer_token}"}

    class _SessionCM:
        async def __aenter__(self) -> ClientSession:
            self._http = httpx2.AsyncClient(headers=headers, timeout=timeout)
            self._transport_cm = streamable_http_client(mcp_url, http_client=self._http)
            read_stream, write_stream = (await self._transport_cm.__aenter__())[:2]
            self._session_cm = ClientSession(read_stream, write_stream)
            self._session = await self._session_cm.__aenter__()
            await self._session.initialize()
            return self._session

        async def __aexit__(self, exc_type, exc, tb) -> None:
            try:
                await self._session_cm.__aexit__(exc_type, exc, tb)
            finally:
                try:
                    await self._transport_cm.__aexit__(exc_type, exc, tb)
                finally:
                    await self._http.aclose()

    return _SessionCM()
