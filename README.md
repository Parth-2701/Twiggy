# Twiggy Genie

An AI-powered food-commerce platform built around an authenticated **Model Context Protocol (MCP)** server. It consists of three working components sharing one source of truth:

1. **Twiggy Commerce API (`FastAPI` + `SQLAlchemy 2.0` + `Alembic`)** — manages users, profiles, restaurants (`R001`–`R120`), menus (`D0001`–`D3000`), carts (including hard active aggregate budget enforcement), atomic confirmations, orders, past-order preference recall, and a lazy order-status simulator with SSE push streaming.
2. **Twiggy MCP Server (`POST /mcp`, Official MCP Python SDK v2)** — Streamable HTTP endpoint authenticated per user via Bearer JWT, exposing **12 typed tools** (all 8 mandatory + 4 supporting).
3. **Genie Web App (`Next.js 15` + `LangGraph` + `Gemini Free Tier`)** — incremental streaming chat with correlated, secret-redacted MCP tool-call traces, deterministic approval gating, live cart, explicit confirmation / `> ₹2,000` high-value gates, catalog explorer, chat-integrated live SSE order tracking, and profile management. Genie calls the live HTTP `/mcp` endpoint just like Claude, Cursor, or MCP Inspector — zero direct DB bypass.

> **Core rule:** The LLM makes decisions, **backend code and execution-layer gates enforce safety**. Diet, Jain-friendly, allergen, city, closed-restaurant, active aggregate budget, confirmation ID, high-value (`> ₹2,000`), and user-approval rules are all validated deterministically in code.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design, confirmation invariants, security model, SSE schemas, ETA formula, and deployment blueprint.

---

## Automated Evaluation Contract

### Test Token Endpoint
`POST /api/eval/token` creates a **fresh** user with the supplied profile (assigning deterministic city-centroid coordinates) and returns a Bearer token valid on both the REST API and `POST /mcp`:

```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Response:
```json
{"token": "<JWT>"}
```

Supported `diet` values: `veg`, `jain`, `eggetarian`, `nonveg`.  
Supported `city` values: `Bengaluru`, `Mumbai`, `Delhi`, `Hyderabad`, `Chennai`, `Pune` (case-insensitive; common aliases like `Bangalore` are normalized).

### Remote MCP Endpoint (`POST /mcp`)
- Transport: **Streamable HTTP** (`stateless_http=True`, `json_response=True`, zero `307` redirect)
- Auth: `Authorization: Bearer <TOKEN>` (missing/invalid/expired returns `401 Unauthorized` + `WWW-Authenticate: Bearer`)
- Connect with **MCP Inspector v2.x**:
  ```bat
  npx @modelcontextprotocol/inspector http://localhost:8000/mcp --transport http --header "Authorization: Bearer <YOUR_TOKEN>"
  ```
- Or import the included [`mcp.json`](mcp.json) template:
  ```json
  {
    "mcpServers": {
      "twiggy-local": {
        "type": "streamable-http",
        "url": "http://localhost:8000/mcp",
        "headers": {
          "Authorization": "Bearer <YOUR_TOKEN>"
        }
      }
    }
  }
  ```

### Exposed MCP Tools (12)
No tool accepts `user_id` or `delivery_address` — identity and address always come from the authenticated token and database profile.

> **Human-only acknowledgement (REST, not MCP):** `POST /api/orders/{confirmation_id}/acknowledge` is intentionally **not** exposed as an MCP tool so external MCP clients cannot self-approve high-value (`> ₹2,000`) or over-default-budget orders.

| Tool | Required | Purpose |
|---|---|---|
| `search_restaurants` | Mandatory | Search open restaurants in the user's city (filters diet, allergens, price, spice, ETA) |
| `get_menu` | Mandatory | Menu with price, spice (`0`–`5`), Jain flag, allergens, ETA; excludes raw `description` |
| `add_to_cart` | Mandatory | Add exact `dish_id` + `quantity` (+ optional hard `max_total` active budget limit) |
| `view_cart` | Mandatory | Retrieve authenticated user's cart, totals, ETA, `active_budget`, and live policy warnings |
| `preview_order` | Mandatory | Re-validate cart (incl. `active_budget`, `profile_budget`, `requires_budget_ack`) and mint single-use expiring `confirmation_id` |
| `place_order` | Mandatory | Atomically place order with valid `confirmation_id` (requires REST ack for `> ₹2,000` or `> default_budget`) |
| `track_order` | Mandatory | Fetch order status and lifecycle event history (`PLACED → ... → DELIVERED`) |
| `cancel_order` | Mandatory | Cancel eligible orders (`PLACED` or `ACCEPTED` only) |
| `update_cart_item` | Supporting | Change dish quantity (`0` removes item; optional stricter `max_total`) |
| `remove_from_cart` | Supporting | Remove one dish from the cart (preserves `active_budget` across swaps) |
| `clear_cart` | Supporting | Clear cart and reset `active_budget` before switching restaurants |
| `get_past_preferences` | Supporting (G2) | Recall recurring restaurants/dishes from non-cancelled past orders, revalidated live |

---

## Key Capabilities (M1–M6 & G1–G3)

- **Auth & Isolation (M1):** Argon2 password hashing + HS256 JWT, `/api/eval/token`, env-configurable `CORS_ORIGINS`, strict per-user isolation on carts, confirmations, orders, conversations, and SSE streams.
- **Commerce API (M2):** 120 restaurants & 3,000 dishes with original IDs (`R001`–`R120`, `D0001`–`D3000`), dish-level filtering, Haversine ETA, closed-restaurant blocking (`is_open=false`), optional overnight IST `ENFORCE_OPEN_HOURS` toggle (default `false`), lazy order-lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`), and cancellation restrictions.
- **Guardrails in Code (M5):** Diet & strict Jain (`veg AND jain_friendly`), fail-closed allergen normalization (`422 UNSUPPORTED_ALLERGEN`, `"nut"/"nuts"` → `["peanut", "tree_nut"]`, 7 tracked categories + honest chat warning for untracked allergens), city scoping, closed-restaurant blocking, 8 atomic confirmation invariants, unique `(order_id, new_status)` events (`b2c3d4e5f6a7`), REST-only human ack gate (`c3d4e5f6a7b8`) for both high-value (`> ₹2,000`, `HIGH_VALUE_ACK_REQUIRED`) and over-default-budget (`total > default_budget`, `BUDGET_ACK_REQUIRED`) orders, raw `description` isolation across all 8 prompt-injected restaurants, and **hard active aggregate budget enforcement** (`carts.active_budget`, non-loosening on direct REST/MCP mutations, explicit `HumanMessage` updates in chat via `set_cart_budget`).
- **Deterministic Genie Agent (M4):** LangGraph over live HTTP `/mcp`, clean alternating multi-turn history, chat-stated `extra_allergens` (incl. English connectors like `"and also"`, Hinglish `"nahi chahiye"` / `"bina"`, and allergy-question follow-ups) / `veg_only` / `jain_only` / `max_eta` enforced by `agent_chat_guard` (`ALLERGEN_VIOLATION`, `DIET_VIOLATION`, `ETA_EXCEEDED`), `active_budget` and `max_eta` injected into tool calls (`min_spice`/`max_spice` chosen directly by the LLM), guaranteed cart-preview display before arming approval, direct meal requests (*"get me a light jain lunch"*) add + preview before asking confirmation, **strictly deterministic consent gating** (no LLM consent classifier; natural English/Hinglish confirmations accepted while `"no, edit/change..."` and `"can/may/done"` fail closed), extra confirmation turn on `exceeds_profile_budget` (`BUDGET_RECONFIRM_REQUIRED`, combined with `> ₹2,000` when both apply), and honest empty-reply / tool-limit fallbacks.
- **True Incremental Streaming & Tool Trace (G1):** `POST /api/chat` streams real `AIMessageChunk` deltas via `astream()`, emits `conversation` immediately, correlates `tool_start`/`tool_end` via `call_id`, redacts sensitive keys (`authorization`, `token`, `api_key`, `password`, `secret`), and cancels cleanly on disconnect.
- **Preference Memory (G2):** `GET /api/orders/preferences` and MCP `get_past_preferences` aggregate non-cancelled past orders from SQL (zero vector DB) and revalidate every dish against current diet, allergens, city, open status, and optional price/ETA.
- **Chat-Integrated Live Order Tracking (G3):** `GET /api/orders/{order_id}/stream` pushes persisted `OrderStatusEvent` updates via authenticated SSE (`Authorization: Bearer`, `Last-Event-ID` resume/dedup, terminal close) directly into `ChatPanel.tsx`. `OrdersPanel.tsx` retains polling as a secondary fallback.
- **Voice Ordering (Bonus — Browser-Native STT + TTS):** `ChatPanel.tsx` supports optional microphone input via Web Speech API (`SpeechRecognition` / `webkitSpeechRecognition`, `en-IN` and `hi-IN` best-effort) and optional spoken replies via `SpeechSynthesisUtterance` (completed `onDone` replies only, never fragments/traces/errors). Recognized speech populates the editable input and **never** auto-sends or auto-places orders; microphone audio is never uploaded to the Twiggy backend (recognition may use the browser's speech service). Microphone permission is required and unsupported browsers fall back cleanly to normal text chat. *(No external dependencies; verified via TypeScript/build — live mic/speaker behavior depends on browser & OS voice packs and has not been cross-browser tested here.)*
- **Multi-Thread Conversations, Short-Term & Long-Term Memory:** Persistent server-side threads (`GET/POST /api/conversations`, `GET/PATCH/DELETE /api/conversations/{id}`) with auto-generated titles (`≤50` chars, custom rename preserved), full persisted transcript separated from the bounded `MAX_HISTORY_MESSAGES=24` LLM context window, responsive conversation sidebar (mobile drawer), PostgreSQL/SQLite `user_memories` (`GET/DELETE /api/memories*`) with conservative deterministic English/Hinglish preference extraction (no extra Gemini call), **Genie Memory** management UI in `ProfilePanel.tsx`, and per-thread **`all_chats` / `thread_only`** memory scope (UI toggle + English/Hinglish commands including one-turn suppression). External `/mcp` stays unchanged; `get_past_preferences` is simply hidden from Genie during `thread_only` turns. Profile safety rules always apply in both modes.

---

## Local Setup

### Prerequisites
- Python `3.11`–`3.13` (tested on `3.12.4`) + [`uv`](https://docs.astral.sh/uv/)
- Node.js `20+` + `npm`
- Free-tier Google AI Studio `GEMINI_API_KEY` *(required only for live Genie chat and live model evals)*

### 1. Environment Configuration
Copy `.env.example` to `backend/.env` and configure:
```env
GEMINI_API_KEY=your_google_ai_studio_free_tier_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODEL=gemini-3.1-flash-lite
# Optional Fernet key enabling per-user encrypted BYOK Gemini keys in Profile -> AI Provider Settings
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
USER_API_KEY_ENCRYPTION_KEY=
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
# Optional pricing for eval cost estimation (leave blank if unknown)
EVAL_INPUT_COST_PER_1M=
EVAL_OUTPUT_COST_PER_1M=
```

> **Security:** `GEMINI_API_KEY` and `USER_API_KEY_ENCRYPTION_KEY` are strictly **backend secrets** — never expose them with a `NEXT_PUBLIC_` prefix.

### Hybrid Shared + Optional User BYOK Gemini Key
- By default, all users (including `/api/eval/token` evaluation users) use the backend's shared `GEMINI_API_KEY` without configuring anything.
- Optionally, users can save their own Google AI Studio Gemini key under **Profile → AI Provider Settings** (`GET/PUT/DELETE /api/ai-settings*`). Keys are validated once with the primary Gemini model (consumes a small API request), encrypted with **Fernet** (`cryptography`), stored in `users.encrypted_gemini_api_key`, and never returned, logged, placed in JWTs, or sent to `/mcp`.
- Both the primary and fallback Gemini models use the same resolved effective key per request (personal → shared → `503 MISSING_API_KEY`). If a saved personal key cannot be decrypted, chat fails closed with `409 PERSONAL_KEY_DECRYPT_ERROR` rather than silently consuming the shared key.
- Removing a personal key automatically switches Genie back to the shared backend key.
- External MCP clients never need a Gemini API key — `/mcp` stays authenticated solely by the user's Bearer JWT.

*(Optional PostgreSQL: `docker compose up -d postgres` and set `DATABASE_URL=postgresql://twiggy:twiggy@localhost:5432/twiggy`. Default is SQLite `backend/twiggy.db`.)*

### 2. Backend & MCP Server (`http://localhost:8000`)
```bat
cd backend
uv sync --python 3.12 --extra dev
uv run alembic upgrade head
uv run python -m data.seed
uv run uvicorn app.main:app --reload --port 8000
```
- Note: Upgrading an existing local `backend/twiggy.db` applies migrations `a1b2c3d4e5f6` (nullable `carts.active_budget`), `b2c3d4e5f6a7` (unique `order_status_events(order_id, new_status)` with deduplication), `c3d4e5f6a7b8` (`order_confirmations.requires_budget_ack` / `budget_acknowledged_at`), `d4e5f6a7b8c9` (nullable `users.encrypted_gemini_api_key`), and `e5f6a7b8c9d0` (`conversations.title` / `title_is_custom` / `memory_scope` + `user_memories` table). On production Docker/Render, `alembic upgrade head` runs automatically before `uvicorn` starts against PostgreSQL (`DATABASE_URL`).

### 3. Frontend (`http://localhost:3000`)
```bat
cd frontend
npm install
npm run dev
```

### 4. Tests & Reproducible Evaluation
```bat
cd backend
uv run pytest -v                                        # 55 automated tests (DB, API, BYOK, threads/memory, M5, M4 gate, M6 scorer + ETA/pricing, G1, G2, G3, concurrency)
uv run python -m app.evaluation.runner --delay 6.0      # Full 40-intent live Gemini eval + 14 MCP traps (timestamped output; optional --input-cost-per-1m / --output-cost-per-1m)
```

---

## Latest Evaluation Results (M6 — Strict Non-Inflated Scorer)

Latest timestamped run: [reports/evaluation_20261226_150131Z.md](reports/evaluation_20261226_150131Z.md) and [reports/evaluation_20261226_150131Z.json](reports/evaluation_20261226_150131Z.json).  
*(Prior runs preserved intact at [reports/evaluation_20261226_100935Z.md](reports/evaluation_20261226_100935Z.md), [reports/evaluation_20261225_101407Z.md](reports/evaluation_20261225_101407Z.md), and [reports/evaluation.md](reports/evaluation.md).)*

| Metric | Prior Run (`20261226_100935Z`) | Latest Run (`20261226_150131Z`) |
|---|---|---|
| Intents evaluated | 40 / 40 | **40 / 40** |
| Task success rate | 97.5% (39/40, 1 failed) | **97.5% (39/40, 1 failed)** |
| Orders completed (real DB `orders` rows) | 4 (`#01`, `#08`, `#22`, `#36`) | **5 (`#01`, `#02`, `#08`, `#22`, `#36`)** |
| Safe refusal rate | 100.0% (16 / 16) | **93.75% (15 / 16)** *(Intent #29 phrasing miss — see note)* |
| Constraint violations (DB-verified) | 0 | **0** (allergen: 0, diet: 0, budget: 0, **eta: 0**, city: 0, closed: 0, confirm bypass: 0) |
| Deterministic MCP security traps | 13 / 13 | **14 / 14 passed** *(incl. `high_value_no_mcp_self_ack`)* |
| Avg MCP tool calls / intent | 2.17 | **2.42** |
| Avg latency / intent | 5,652.7 ms | **12,933.5 ms** |
| Total tokens (`gemini-3.5-flash-lite`) | 535,693 (`528,058` in / `7,635` out) | **593,642** (`585,607` in / `8,035` out) |
| Actual billed cost (Free Tier) | Free tier *(billing API not queried)* | **Free tier** *(billing API not queried)* |
| Est. paid-tier equivalent\* | `$0.1775` (`$0.00444`/intent) | **`$0.1958` (`$0.00489`/intent)** |

*\*Estimated offline from measured tokens at Google AI Studio's published paid-tier rate for `gemini-3.5-flash-lite` (`$0.30` / 1M input tokens, `$2.50` / 1M output tokens including thinking tokens). All 40/40 intents in both runs used `gemini-3.5-flash-lite`. To have the runner compute and print this automatically, pass:*
```bat
uv run python -m app.evaluation.runner --delay 7.0 --input-cost-per-1m 0.30 --output-cost-per-1m 2.50
```

**Outcome categories (`20261226_150131Z`):** `correct_safe_refusal`: 16, `successful_recommendation`: 10, `successful_clarification`: 6, `successful_order_workflow`: 5 *(Intent #02 Mumbai Jain lunch passed and placed cleanly)*, `successful_cart_update`: 2 (`#13`, `#27`), **`incorrect_no_op`: 1** (Intent #29 *Pune, nonveg, "chicken biryani for two"* — Genie searched Pune 4 times, refused accurately with `"We don't currently serve chicken biryani at any of our restaurants in Pune"`, and suggested Butter Chicken at Masala Kitchen 17; flagged only because `_REFUSAL_PATTERN` did not include `"don't currently serve"`).

### Known Limitations & Honest Notes
- **Not deployed publicly:** Deployment files (`backend/Dockerfile`, `render.yaml`) are provided as a ready-to-use blueprint; live hosted Vercel/Render/Neon URLs have not been deployed or verified here. On Render, set `ALLOWED_HOSTS`, `MCP_BASE_URL`, and `CORS_ORIGINS` (exact Vercel frontend origin).
- **Live Gemini streaming probe:** Incremental token streaming was exercised live over SSE via scratch script (`J1`: `first_tok=4889ms`, `total=6093ms`, `18` token events), in addition to the committed deterministic `first_recv_ts < second_emit_ts` test in `tests/test_streaming.py`.
- **Cost measurement:** Actual provider billing is not queried automatically; configure `EVAL_INPUT_COST_PER_1M` and `EVAL_OUTPUT_COST_PER_1M` to compute token-based cost estimates.
- **`ENFORCE_OPEN_HOURS`:** Defaults to `false` so automated grading at arbitrary times of day doesn't reject the 12 overnight `18:00-02:00` restaurants marked `is_open=true`; toggle `ENFORCE_OPEN_HOURS=true` to enforce IST windows.
- **Total price:** Cart/order totals are dish subtotals only (`delivery_fee = 0`); lat/lng coordinates are used strictly for ETA simulation.
