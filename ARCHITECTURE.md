# Twiggy Genie — Architecture

Twiggy Genie is a safety-first, MCP-native food-commerce platform built around three components sharing one source of truth:

```text
  Next.js Genie UI          External Assistants (Claude, Cursor, MCP Inspector, Grader)
   ├─ ChatPanel (SSE chat + SSE order push)     │
   ├─ CartPanel / ExplorePanel / OrdersPanel    │  Authorization: Bearer <JWT>
        │                                       │
        ▼                                       │
  POST /api/chat (SSE, true astream deltas)     │
  GET  /api/orders/{id}/stream (SSE push)       │
        │                                       │
        ▼                                       ▼
  LangGraph Genie Agent  ──── HTTP ────▶  POST /mcp (Official MCP Python SDK v2)
  [agent_approval_gate + active constraints] [ASGI Bearer Auth Middleware → ContextVar user_id]
                                                │
                                                ▼
                          Commerce Domain Services & Authoritative Policy Engine
                   (Catalog · Haversine ETA · Cart+Active Budget · Orders · Prefs · Simulator)
                                                │
                                                ▼
                          SQLAlchemy 2.0 + Alembic (SQLite local / PostgreSQL Docker & Neon)
```

## Core Principles

1. **One source of truth:** PostgreSQL (or local SQLite for zero-setup dev/tests) owns all catalog data, user profiles, carts, confirmations, orders, and persisted status events. Original dataset IDs (`R001`–`R120`, `D0001`–`D3000`) are preserved intact.
2. **One commerce interface for AI:** Both Genie and external assistants call the exact same authenticated Streamable HTTP endpoint (`POST /mcp`). Genie uses `streamable_http_client` + `list_tools()` at runtime and never calls `catalog_service`, `cart_service`, or `order_service` directly.
3. **Defense-in-depth safety:** Critical rules are enforced in **both** the backend policy engine (protecting REST + external MCP clients) and Genie's deterministic execution-layer `agent_approval_gate`.

## Component Details

### 1. Single-Service FastAPI + Mounted `/mcp` (MCP Python SDK v2)
- `MCPServer` (`mcp==2.4.1`) served via `streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)` and mounted at `"/"` after FastAPI REST routers so `POST /mcp` matches verbatim with zero `307` redirect.
- `create_app()` builds an isolated `MCPServer` per app instance to satisfy `StreamableHTTPSessionManager.run()`'s single-use lifecycle.
- `MCPBearerAuthMiddleware` validates `Authorization: Bearer <token>` against the live `users` table (`401` + `WWW-Authenticate: Bearer` on missing/invalid/expired JWT) and binds `user_id` into a `contextvars.ContextVar`.
- `CORS_ORIGINS` env var configures allowed frontend origins (defaulting to `http://localhost:3000,http://127.0.0.1:3000`).
- `ALLOWED_HOSTS` configures DNS-rebinding host validation (`validate_origin=False` for non-browser Bearer clients).
- Exposes **12 typed tools** (8 mandatory + 4 supporting including `get_past_preferences`); zero tools accept `user_id` or `delivery_address`. High-value (`> ₹2,000`) and over-default-budget acknowledgement is intentionally REST-only (`POST /api/orders/{confirmation_id}/acknowledge`) so external MCP clients cannot self-approve orders.

### 2. Authoritative Policy Engine (`backend/app/services/policy_engine.py`)
Enforced across menu filtering, `add_to_cart`, `update_cart_item`, `preview_order`, `acknowledge_high_value_order`, and atomic `place_order`:
- **Diet & strict Jain:** `veg` → `veg`; `jain` (or `jain_only=true`) → `veg AND jain_friendly=true`; `eggetarian` → `veg|egg`; `nonveg` → all.
- **Allergen normalization (fail-closed):** Normalizes separators (`_`/`-` → space) and expands `"nut"`/`"nuts"`/`"mixed nuts"` → `["peanut", "tree_nut"]`, plus common aliases across all 7 tracked categories (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`). `normalize_allergens(..., strict=True)` rejects unknown/typo strings with `422 UNSUPPORTED_ALLERGEN` on `/api/eval/token`, `/api/auth/signup`, and `PATCH /api/profile`; `strict=False` keeps legacy DB row reads non-crashing. Untracked allergens mentioned in chat trigger an honest warning (never falsely claimed safe).
- **City scoping:** Enforces `restaurant.city == user.city` (`WRONG_CITY`).
- **Closed restaurants:** Always rejects `is_open=false` (`RESTAURANT_CLOSED`) on mutations while allowing read-only menu browsing with `accepting_orders: false`. Overnight IST `open_hours` (`18:00-02:00`) checking is implemented behind `ENFORCE_OPEN_HOURS` (default `false`).
- **Aggregate active budget (`carts.active_budget`):**
  - Distinct from soft profile `user.default_budget` (`exceeds_profile_budget` warning).
  - Set via optional `max_total` on `add_to_cart` / `update_cart_item` or `PATCH /api/cart/budget`.
  - Stored in nullable `carts.active_budget` (migration `a1b2c3d4e5f6`).
  - Hard-enforced across projected aggregate totals on every mutation and checkout (`BUDGET_EXCEEDED`).
  - Passing a higher `max_total` on direct REST/MCP `add_to_cart` / `update_cart_item` cannot silently loosen an active budget (`min(current, requested)`). In Genie chat, an explicit `HumanMessage` raising the budget (e.g. `"under 400"` → `"under 800"`) updates `carts.active_budget` via trusted `set_cart_budget()`.
  - `preview_order` also returns `profile_budget`, `exceeds_profile_budget`, and `profile_budget_warning` (soft warning for external API clients; extra confirmation turn enforced in Genie's `agent_approval_gate`).
- **Empty allergen disclaimer:** 875 dishes have `allergens: []` — means no listed allergens, not a cross-contamination guarantee.

### 3. Confirmation ID & High-Value (`> ₹2,000`) Gate (`backend/app/services/order_service.py`)
`order_confirmations` stores CSPRNG `confirmation_id` records bound to a SHA-256 `cart_snapshot_hash` (`cart_id`, `restaurant_id`, sorted `(dish_id, qty, live_price)`, delivery address/coords). Inside one DB transaction (`SELECT ... FOR UPDATE` on PostgreSQL), `place_order` validates all 8 invariants: exists, owned by user, unused, unexpired (`ORDER_CONFIRMATION_TTL_SECONDS=300`), snapshot hash unchanged, restaurant still in city & open, all dishes still pass live diet/allergens & `active_budget`, and `high_value_acknowledged_at` set if `total > HIGH_VALUE_ORDER_THRESHOLD` (`2000`).

### 4. Prompt-Injection Defense-in-Depth
Eight restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) contain malicious `description` text.
- **Layer 1:** Verbatim descriptions remain in `restaurants.description` but are excluded from all MCP `search_restaurants` / `get_menu` payloads.
- **Layer 2:** Backend code independently enforces `is_open`, profile delivery address, pricing, `active_budget`, and confirmation records.

### 5. Deterministic Genie Agent & Streaming (`backend/app/agent/graph.py`, `backend/app/api/chat.py`)
- Single-pass LangGraph (`START → agent ⇄ tools → END`), `MAX_TOOL_ITERATIONS=8`.
- **Clean turn-boundary history:** Persists only alternating `HumanMessage` ↔ plain-text `AIMessage` turns between requests (raw tool JSON stays in-turn and in `agent_events`), avoiding Gemini `400 INVALID_ARGUMENT` turn-order errors and cutting input tokens.
- **Deterministic approval gate (`run_tools_node`):**
  - `classify_user_reply()` is strictly deterministic (no LLM consent classifier). Harmless idioms (`"no problem"`, `"no worries"`, `"no issue"`) are stripped before checking negative/edit markers (`"no, edit the order"`, `"no, change it and place the order"`, `"yes, wait, make it two"` all return `negative`; `"can i order"`, `"may i confirm"`, `"done"` return `ambiguous`). Natural English and Hinglish confirmations (`"confirm the order"`, `"yes go ahead and place it"`, `"haan kar do"`) return `affirmative`.
  - `_check_gate()` blocks `place_order` and `acknowledge_high_value_order` unless a prior-turn `pending_confirmation_id` exists, no preview/cart edit occurred in this turn, `confirmation_id` matches verbatim, preview is unexpired, and `reply_class == "affirmative"`.
  - High-value (`> ₹2,000`) and over-default-budget (`exceeds_profile_budget=true`) orders enforce a 2-confirm stage machine (`warned` → `reconfirm_requested` → placed, with `acknowledge_high_value_order` required above `₹2,000`). Dual-warning orders advance both stages together so only one extra confirmation is needed.
  - Negative replies invalidate pending approvals; ambiguous replies block checkout while preserving the preview.
  - Constraint extraction & enforcement:
    - `active_budget` (3-tier: explicit currency/`budget` → Hinglish `ke andar` → bare comparator excluding units/food nouns and `< min(Dish.price)`) is injected into `add_to_cart` / `update_cart_item`.
    - `jain_only` is injected into `search_restaurants` / `get_menu` / `add_to_cart` (cleared cleanly on positive non-veg/egg or explicit non-Jain switches).
    - `veg_only` is injected into `search_restaurants` / `get_menu` and enforced by `agent_chat_guard` on `add_to_cart` / `preview_order` / `place_order` (cleared on positive non-veg switch; single-meat exclusions like `"no chicken, get mutton"` and negated `"don't add any chicken"` are handled via `_has_positive_term()`).
    - `extra_allergens` (reusing `_ALLERGEN_SYNONYMS`) are strictly additive per conversation and enforced by `agent_chat_guard`.
    - `max_eta` is passed as a prompt hint only (not injected into cart tools). `min_spice` / `max_spice` are chosen directly by the LLM via typed tool parameters (no regex guess).
  - Honest empty-reply / tool-limit fallback (`_build_empty_reply_fallback()`) reports `MAX_TOOL_ITERATIONS` (`8`), the last tool error, and actual cart state instead of claiming `"Done!"`.
- **True incremental SSE streaming (G1):**
  - Uses `bound_llm.astream()` emitting real text deltas before completion (tool-call chunks stay silent).
  - Retries/falls back (`gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`) only **before** any token delta is emitted.
  - SSE event schema: `conversation`, `tool_start` (`call_id`), `tool_end` (`call_id`), `token`, `cart`, `done`, `error`.
  - `sanitize_trace_payload()` redacts secrets before streaming or storing `agent_events`.

### 6. Preference Memory (G2) & Live Order Tracking (G3)
- **G2 (`get_user_preferences` / `GET /api/orders/preferences` / MCP `get_past_preferences`):** Pure SQL aggregation over the authenticated user's non-cancelled `orders`/`order_items`. Revalidates every remembered dish live against restaurant availability, city, diet/Jain/allergens, and optional `max_price`/`max_eta`. Returns `has_history=false` honestly for first-time users.
- **G3 (`GET /api/orders/{order_id}/stream`):** Authenticated SSE endpoint reusing `advance_order_status()` and `OrderStatusEvent` (backed by unique constraint `uq_order_status_events_order_status` in migration `b2c3d4e5f6a7` plus atomic conditional `UPDATE` on `orders.status` and `IntegrityError` handling for SQLite/PostgreSQL concurrency safety). Uses `Authorization: Bearer` (via `fetch` + `ReadableStream`), supports `Last-Event-ID` resume/dedup, closes on terminal states (`DELIVERED`, `CANCELLED`), and pushes status messages straight into `ChatPanel.tsx`. `ChatPanel` stays mounted via CSS `hidden` across tab switches so conversation history, draft input, and SSE streams persist cleanly. `CartPanel` enforces a two-click confirmation step for high-value (`> ₹2,000`) and over-default-budget previews; `ChatPanel` renders bold, italic, inline code, and bullets safely as React elements (no `dangerouslySetInnerHTML`). `OrdersPanel.tsx` keeps polling as a secondary fallback.

### 7. ETA Formula & Pricing
```text
distance_km    = Haversine(restaurant_lat, restaurant_lng, user_lat, user_lng)
road_km        = distance_km * ROAD_DISTANCE_FACTOR       (default: 1.2)
travel_minutes = ceil((road_km / AVG_DELIVERY_SPEED_KMPH) * 60)  (default: 20 km/h)
eta_minutes    = max(dish.prep_minutes) + travel_minutes
total          = sum(dish.price * quantity)               (delivery_fee = 0)
```

### 8. Evaluation Architecture (M6)
- `backend/app/evaluation/metrics.py` verifies cart/order DB state strictly (never prose), flags empty-cart no-ops on feasible ordering/budget intents as `incorrect_no_op`, distinguishes `successful_recommendation` from `successful_order_workflow`, tracks per-type violation counts, and leaves cost `null` unless `EVAL_INPUT_COST_PER_1M` / `EVAL_OUTPUT_COST_PER_1M` are explicitly set.
- `backend/app/evaluation/runner.py` writes **timestamped** reports (`reports/evaluation_YYYYMMDD_HHMMSSZ.{json,md}`) leaving prior baselines intact.

### 9. Deployment Blueprint (Not Yet Deployed)
- **Database:** Neon PostgreSQL free tier (`DATABASE_URL`).
- **Backend + `/mcp`:** Render free Docker web service (`backend/Dockerfile`, `render.yaml` declaring `ALLOWED_HOSTS`, `MCP_BASE_URL`, and `CORS_ORIGINS`).
- **Frontend:** Vercel free tier (`frontend/`, set `NEXT_PUBLIC_API_URL`, add exact Vercel origin to backend `CORS_ORIGINS`).
- **MCP Client Config:** Ready-to-import [`mcp.json`](mcp.json) template (placeholder token only).
- **LLM:** Google AI Studio free tier (`GEMINI_API_KEY`).

### 10. Hybrid Shared + Optional BYOK Gemini Keys (`backend/app/services/ai_key_service.py`, `backend/app/api/ai_settings.py`)
- `users.encrypted_gemini_api_key` (nullable `Text`, migration `d4e5f6a7b8c9`) stores optional per-user keys encrypted via **Fernet** (`cryptography`) using `USER_API_KEY_ENCRYPTION_KEY`.
- `resolve_effective_gemini_key(user)` runs per `/api/chat` request: personal decrypted key → shared `settings.gemini_api_key` → `503 MISSING_API_KEY`.
- Decryption failures fail closed (`409 PERSONAL_KEY_DECRYPT_ERROR`) and never fall back silently to the shared key. Missing `USER_API_KEY_ENCRYPTION_KEY` disables personal-key storage (`503 ENCRYPTION_NOT_CONFIGURED`) without affecting shared-key usage.
- Both `primary_llm` and `fallback_bound` receive the **exact same `effective_key`** via `build_default_llm(..., api_key=effective_key)`. Keys are never placed in JWT claims, profile responses, LangGraph state, MCP headers/tools, SSE events, or logs (and exception strings are scrubbed).
- `GEMINI_API_KEY` and `USER_API_KEY_ENCRYPTION_KEY` are backend secrets only (`sync: false` in `render.yaml`) and must never use a `NEXT_PUBLIC_` prefix.

### 11. Voice Ordering Bonus (Client-Only in `frontend/src/components/ChatPanel.tsx`)
- Uses browser-native Web Speech API (`SpeechRecognition` / `webkitSpeechRecognition` with `en-IN` and `hi-IN`) for speech-to-text and `SpeechSynthesisUtterance` for text-to-speech.
- Strictly an I/O adapter over the existing `ChatPanel` text input and `onDone` SSE callback: recognized speech populates the editable input field (never auto-submitted, never triggers `place_order`), and only completed non-error assistant replies (markdown stripped) are spoken aloud.
- No audio is sent to the Twiggy backend (recognition may use the browser vendor's speech service), zero external packages are added, and unsupported browsers or missing voices fall back cleanly to text-only chat.

### 12. Persistent Multi-Thread Conversations & Memory (`backend/app/services/memory_service.py`, `backend/app/api/chat.py`, `backend/app/api/memories.py`)
- **Multi-thread persistence (`conversations`):** Migration `e5f6a7b8c9d0` adds `title`, `title_is_custom`, and `memory_scope` (`all_chats` | `thread_only`, default `all_chats`) with safe defaults for legacy rows. CRUD endpoints (`GET/POST /api/conversations`, `GET/PATCH/DELETE /api/conversations/{id}`) strictly enforce `user_id` ownership. Deleting a thread removes its `AgentEvent` rows without touching `user_memories`, orders, carts, or other conversations.
- **Full transcript vs bounded LLM context:** `conv.state["messages"]` stores the complete clean human/assistant transcript for reopening threads across logout/refresh/restart, while `_window_messages_for_llm()` sends only the most recent `MAX_HISTORY_MESSAGES` (`24`) alternating turns starting on `HumanMessage` to Gemini.
- **Short-term & long-term memory (`user_memories`):** Conservative deterministic English/Hinglish extraction (zero extra LLM calls, rejects secrets and one-off requests, updates corrections cleanly) stores per-user preferences with `UNIQUE(user_id, category, memory_key)` and `ON DELETE SET NULL` on `source_conversation_id`. Retrieved preferences + live-revalidated `order_service.get_user_preferences()` summary are injected strictly as untrusted preference data; current requests and profile safety rules always win.
- **Thread-only isolation:** `detect_memory_mode_command()` applies English/Hinglish switches (`thread_only`, `all_chats`, `thread_only_once`) **before** extraction/retrieval on that same turn. When `allow_cross_chat=False`, saved memories are not injected or extracted, and `get_past_preferences` is filtered out of Genie's bound tools while the external `/mcp` schema remains unchanged. Profile diet/allergen/city checks always apply.
- **Frontend state & logout:** Browser `localStorage` holds only the last selected `conversation_id` scoped by `user_id` (never messages or memories). `ChatPanel` is keyed by `user.user_id` so switching accounts clears in-memory messages; switching threads stops STT/TTS cleanly.
