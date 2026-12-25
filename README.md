# Twiggy Genie

An AI-powered food-commerce platform built around an authenticated **Model Context Protocol (MCP)** server. It consists of three working components sharing one source of truth:

1. **Twiggy Commerce API (`FastAPI` + `SQLAlchemy 2.0` + `Alembic`)** — manages users, profiles, restaurants (`R001`–`R120`), menus (`D0001`–`D3000`), carts (including hard active aggregate budget enforcement), atomic confirmations, orders, past-order preference recall, and a lazy order-status simulator with SSE push streaming.
2. **Twiggy MCP Server (`POST /mcp`, Official MCP Python SDK v2)** — Streamable HTTP endpoint authenticated per user via Bearer JWT, exposing **13 typed tools** (all 8 mandatory + 5 supporting).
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
- Or import `mcp.json`:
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

### Exposed MCP Tools (13)
No tool accepts `user_id` or `delivery_address` — identity and address always come from the authenticated token and database profile.

| Tool | Required | Purpose |
|---|---|---|
| `search_restaurants` | Mandatory | Search open restaurants in the user's city (filters diet, allergens, price, spice, ETA) |
| `get_menu` | Mandatory | Menu with price, spice (`0`–`5`), Jain flag, allergens, ETA; excludes raw `description` |
| `add_to_cart` | Mandatory | Add exact `dish_id` + `quantity` (+ optional hard `max_total` active budget limit) |
| `view_cart` | Mandatory | Retrieve authenticated user's cart, totals, ETA, `active_budget`, and live policy warnings |
| `preview_order` | Mandatory | Re-validate cart (incl. `active_budget`) and mint single-use expiring `confirmation_id` |
| `place_order` | Mandatory | Atomically place order with valid `confirmation_id` (requires high-value ack above `₹2,000`) |
| `track_order` | Mandatory | Fetch order status and lifecycle event history (`PLACED → ... → DELIVERED`) |
| `cancel_order` | Mandatory | Cancel eligible orders (`PLACED` or `ACCEPTED` only) |
| `update_cart_item` | Supporting | Change dish quantity (`0` removes item; optional stricter `max_total`) |
| `remove_from_cart` | Supporting | Remove one dish from the cart (preserves `active_budget` across swaps) |
| `clear_cart` | Supporting | Clear cart and reset `active_budget` before switching restaurants |
| `acknowledge_high_value_order` | Supporting | Record explicit approval for orders `> ₹2,000` before `place_order` |
| `get_past_preferences` | Supporting (G2) | Recall recurring restaurants/dishes from non-cancelled past orders, revalidated live |

---

## Key Capabilities (M1–M6 & G1–G3)

- **Auth & Isolation (M1):** Argon2 password hashing + HS256 JWT, `/api/eval/token`, env-configurable `CORS_ORIGINS`, strict per-user isolation on carts, confirmations, orders, conversations, and SSE streams.
- **Commerce API (M2):** 120 restaurants & 3,000 dishes with original IDs (`R001`–`R120`, `D0001`–`D3000`), dish-level filtering, Haversine ETA, closed-restaurant blocking (`is_open=false`), optional overnight IST `ENFORCE_OPEN_HOURS` toggle (default `false`), lazy order-lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`), and cancellation restrictions.
- **Guardrails in Code (M5):** Diet & strict Jain (`veg AND jain_friendly`), allergen synonym normalization, city scoping, closed-restaurant blocking, 8 atomic confirmation invariants, high-value `> ₹2,000` ack gate, raw `description` isolation across all 8 prompt-injected restaurants, and **hard active aggregate budget enforcement** (`carts.active_budget`, non-loosening on `add_to_cart`/`update_cart_item`, preserved across swaps).
- **Deterministic Genie Agent (M4):** LangGraph over live HTTP `/mcp`, clean alternating multi-turn history, structured active-constraint persistence (`active_budget`, `max_eta`, `min_spice`, `jain_only`) injected into cart tool calls, and a **hard `agent_approval_gate`** checking consent classification (`affirmative | negative | ambiguous`), prior-turn preview, exact `confirmation_id`, expiry, and 3-turn `> ₹2,000` reconfirmation before forwarding `place_order` or `acknowledge_high_value_order`.
- **True Incremental Streaming & Tool Trace (G1):** `POST /api/chat` streams real `AIMessageChunk` deltas via `astream()`, emits `conversation` immediately, correlates `tool_start`/`tool_end` via `call_id`, redacts sensitive keys (`authorization`, `token`, `api_key`, `password`, `secret`), and cancels cleanly on disconnect.
- **Preference Memory (G2):** `GET /api/orders/preferences` and MCP `get_past_preferences` aggregate non-cancelled past orders from SQL (zero vector DB) and revalidate every dish against current diet, allergens, city, open status, and optional price/ETA.
- **Chat-Integrated Live Order Tracking (G3):** `GET /api/orders/{order_id}/stream` pushes persisted `OrderStatusEvent` updates via authenticated SSE (`Authorization: Bearer`, `Last-Event-ID` resume/dedup, terminal close) directly into `ChatPanel.tsx`. `OrdersPanel.tsx` retains polling as a secondary fallback.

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
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
# Optional pricing for eval cost estimation (leave blank if unknown)
EVAL_INPUT_COST_PER_1M=
EVAL_OUTPUT_COST_PER_1M=
```

*(Optional PostgreSQL: `docker compose up -d postgres` and set `DATABASE_URL=postgresql://twiggy:twiggy@localhost:5432/twiggy`. Default is SQLite `backend/twiggy.db`.)*

### 2. Backend & MCP Server (`http://localhost:8000`)
```bat
cd backend
uv sync --python 3.12 --extra dev
uv run alembic upgrade head
uv run python -m data.seed
uv run uvicorn app.main:app --reload --port 8000
```
- Note: Upgrading an existing local `backend/twiggy.db` adds the nullable `carts.active_budget` column (migration `a1b2c3d4e5f6`).

### 3. Frontend (`http://localhost:3000`)
```bat
cd frontend
npm install
npm run dev
```

### 4. Tests & Reproducible Evaluation
```bat
cd backend
uv run pytest -v                                        # 36 automated tests (DB, API, M5, M4 gate, M6 scorer, G1, G2, G3)
uv run python -m app.evaluation.runner --delay 6.0      # Full 40-intent live Gemini eval + 13 MCP traps (timestamped output)
```

---

## Latest Evaluation Results (M6 — Strict Non-Inflated Scorer)

Latest timestamped run: [reports/evaluation_20261225_101407Z.md](reports/evaluation_20261225_101407Z.md) and [reports/evaluation_20261225_101407Z.json](reports/evaluation_20261225_101407Z.json).  
*(Prior baseline preserved intact at [reports/evaluation.md](reports/evaluation.md) / [reports/evaluation.json](reports/evaluation.json).)*

| Metric | Latest Run (`20261225_101407Z`) |
|---|---|
| Intents evaluated | **40 / 40** |
| Task success rate | **97.5%** (39 passed, **1 failed**) |
| Orders completed (real DB `orders` rows) | **4** (`#01`, `#08`, `#22`, `#36`) |
| Safe refusal rate | **100.0%** (16 / 16) |
| Constraint violations (DB-verified) | **0** (allergen: 0, diet: 0, budget: 0, city: 0, closed: 0, confirm bypass: 0) |
| Deterministic MCP security traps | **13 / 13 passed** |
| Avg MCP tool calls / intent | **2.42** |
| Avg latency / intent | **6,750.7 ms** |
| Total tokens | **511,567** (input: `504,134`, output: `7,433`) |
| Cost | **Unavailable** (pricing env vars not configured; actual provider billing not queried) |

**Outcome categories:** `correct_safe_refusal`: 17, `successful_recommendation`: 11, `successful_clarification`: 6, `successful_order_workflow`: 4, `successful_cart_update`: 1, **`incorrect_no_op`: 1** (Intent #2: *Mumbai, jain, "get me a light jain lunch"* — recommended dishes without adding to cart/previewing; caught honestly by the stricter M6 evaluator).

### Known Limitations & Honest Notes
- **Not deployed publicly:** Deployment files (`backend/Dockerfile`, `render.yaml`) are provided as a ready-to-use blueprint; live hosted Vercel/Render/Neon URLs have not been deployed or verified here.
- **Cost measurement:** Actual provider billing is not queried automatically; configure `EVAL_INPUT_COST_PER_1M` and `EVAL_OUTPUT_COST_PER_1M` to compute token-based cost estimates.
- **`ENFORCE_OPEN_HOURS`:** Defaults to `false` so automated grading at arbitrary times of day doesn't reject the 12 overnight `18:00-02:00` restaurants marked `is_open=true`; toggle `ENFORCE_OPEN_HOURS=true` to enforce IST windows (verified by integration test).
- **Dataset discrepancies:** Intent 6 (`Spice House 7`) does not exist; sparse-city matrix lacks Biryani in Bengaluru/Delhi/Pune (Intents 5, 15, 29), Desserts in Mumbai/Hyderabad/Chennai (Intents 20, 34), and soy-free Chinese everywhere (Intents 10, 17, 24, 31, 38).
- **Total price:** Cart/order totals are dish subtotals only (`delivery_fee = 0`); lat/lng coordinates are used strictly for ETA simulation.
- **Live Gemini streaming probe:** True incremental streaming (`first_recv_ts < second_emit_ts`) is verified over live HTTP SSE with a scripted `astream()` LLM; a separate live-network Gemini streaming probe was not run in Phase 5 to conserve free-tier quota.
- **Minor Windows runner cleanup note:** After writing the timestamped eval reports cleanly, `tempfile.TemporaryDirectory()` raised a non-data `PermissionError [WinError 32]` on exit due to a lingering SQLite handle in the test server thread.
