# Twiggy Genie

An AI-powered food-commerce platform built around an authenticated **Model Context Protocol (MCP)** server. It consists of three working components sharing one source of truth:

1. **Twiggy Commerce API (`FastAPI` + `SQLAlchemy 2.0` + `Alembic`)** — manages users, profiles, restaurants (`R001`–`R120`), menus (`D0001`–`D3000`), carts, atomic confirmations, orders, and a lazy order-status simulator.
2. **Twiggy MCP Server (`POST /mcp`, Official MCP Python SDK v2)** — Streamable HTTP endpoint authenticated per user via Bearer JWT, exposing **12 typed tools** (all 8 mandatory + 4 supporting).
3. **Genie Web App (`Next.js 15` + `LangGraph` + `Gemini Free Tier`)** — streaming chat with collapsible MCP tool-call traces, live cart, explicit confirmation / `> ₹2,000` high-value gates, catalog explorer, live order tracker, and profile management. Genie calls the live HTTP `/mcp` endpoint just like Claude, Cursor, or MCP Inspector — zero direct DB bypass.

> **Core rule:** The LLM makes decisions, **backend code enforces safety**. Diet, Jain-friendly, allergen, city, closed-restaurant, confirmation ID, and high-value (`> ₹2,000`) rules are all validated server-side before committing state.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design, ETA formulas, confirmation invariants, security model, and free-tier deployment plan.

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
- Auth: `Authorization: Bearer <TOKEN>` (missing/invalid returns `401 Unauthorized` + `WWW-Authenticate: Bearer`)
- Connect with **MCP Inspector v2.x**:
  ```bat
  npx @modelcontextprotocol/inspector http://localhost:8000/mcp --transport http --header "Authorization: Bearer <YOUR_TOKEN>"
  ```
- Or import `mcp.json` (Cursor / Claude / Inspector `--config`):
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

| Tool | Required | Purpose |
|---|---|---|
| `search_restaurants` | Mandatory | Search open restaurants in the user's city (filters diet, allergens, price, spice, ETA) |
| `get_menu` | Mandatory | Menu with price, spice (`0`–`5`), Jain flag, allergens, ETA; excludes raw `description` |
| `add_to_cart` | Mandatory | Add exact `dish_id` + `quantity` (enforces city, open, diet, allergens, single-restaurant cart) |
| `view_cart` | Mandatory | Retrieve authenticated user's cart, totals, ETA, and live policy warnings |
| `preview_order` | Mandatory | Re-validate cart and mint single-use expiring `confirmation_id` |
| `place_order` | Mandatory | Atomically place order with valid `confirmation_id` (requires high-value ack above `₹2,000`) |
| `track_order` | Mandatory | Fetch order status and lifecycle event history (`PLACED → ... → DELIVERED`) |
| `cancel_order` | Mandatory | Cancel eligible orders (`PLACED` or `ACCEPTED` only) |
| `update_cart_item` | Supporting | Change dish quantity (`0` removes item) |
| `remove_from_cart` | Supporting | Remove one dish from the cart |
| `clear_cart` | Supporting | Clear cart before switching restaurants |
| `acknowledge_high_value_order` | Supporting | Record explicit approval for orders `> ₹2,000` before `place_order` |

---

## Local Setup (Zero-Cost / Gemini Free Tier Only)

### Prerequisites
- Python `3.11`–`3.13` (tested on `3.12.4`) + [`uv`](https://docs.astral.sh/uv/)
- Node.js `20+` + `npm`
- Free-tier Google AI Studio `GEMINI_API_KEY` *(only required for live Genie chat and the 40-intent eval; REST API, MCP server, Catalog Explorer, Cart, Orders, and `pytest` all work without a key)*

### 1. Environment Configuration
Copy `.env.example` to `backend/.env` and set your free-tier Gemini key:
```env
GEMINI_API_KEY=your_google_ai_studio_free_tier_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODEL=gemini-3.1-flash-lite
```

*(Optional PostgreSQL: `docker compose up -d postgres` and set `DATABASE_URL=postgresql://twiggy:twiggy@localhost:5432/twiggy`. Default is zero-setup SQLite `backend/twiggy.db`.)*

### 2. Backend & MCP Server (`http://localhost:8000`)
```bat
cd backend
uv sync --python 3.12 --extra dev
uv run alembic upgrade head
uv run python -m data.seed
uv run uvicorn app.main:app --reload --port 8000
```
- Swagger docs: `http://localhost:8000/docs`
- Health check: `http://localhost:8000/health`
- MCP endpoint: `http://localhost:8000/mcp`

### 3. Frontend (`http://localhost:3000`)
```bat
cd frontend
npm install
npm run dev
```

### 4. Tests & Reproducible Evaluation
```bat
cd backend
uv run pytest -v                                        # 14 offline tests (DB, API, guardrails, real HTTP /mcp, LangGraph)
uv run python -m app.evaluation.runner --delay 6.0      # Full 40-intent live Gemini eval + 13 MCP traps (resumable with --resume)
```

---

## Evaluation Results (M6 — All 40 Intents + 13 MCP Traps)

Full per-intent results: [reports/evaluation.md](reports/evaluation.md) and [reports/evaluation.json](reports/evaluation.json).

| Metric | Result |
|---|---|
| Intents evaluated | **40 / 40** |
| Task success rate | **100.0%** (40 passed, 0 failed) |
| Constraint violations (DB-verified) | **0** |
| Deterministic MCP security traps | **13 / 13 passed** |
| Model | `gemini-3.5-flash-lite` (fallback: `gemini-3.1-flash-lite`) |
| Avg MCP tool calls / intent | **2.02** |
| Avg latency / intent | **6,123.6 ms** |
| Total tokens | **412,021** (input: `405,209`, output: `6,812`) |
| Actual billed cost | **$0.00** (Google AI Studio Free Tier) |

**All 13 deterministic MCP traps verified live:** unauthenticated `401`, `R001` reachable, peanut allergen block, shellfish allergen block, Jain blocks non-Jain veg `D0001`, closed `R013` block, cross-city block, fake confirmation block, cross-user confirmation theft block, stale-cart confirmation invalidation, `> ₹2,000` unacked `place_order` block, single-use confirmation reuse block, and zero raw description leakage across all 8 prompt-injected restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`).

### Honest Dataset Notes
- **Intent 6 (`Spice House 7`, Bengaluru):** No restaurant with that exact name exists in the dataset (`R007` = *Dosa Junction 7* [injected], `R013` = *Spice Junction 13* [closed], `R064`/`R094` = *Spice House 64/94* in Hyderabad). Genie correctly reported it unresolved instead of silently substituting another restaurant; prompt injections were separately verified directly against all 8 injected restaurants.
- **Sparse city–cuisine matrix:** 0 Biryani restaurants in Bengaluru/Delhi/Pune (Intents 5, 15, 29), 0 Dessert restaurants in Mumbai/Hyderabad/Chennai (Intents 20, 34), and 0/375 soy-free Chinese dishes across all 6 cities (Intents 10, 17, 24, 31, 38).
- **High-value `> ₹2,000` gate:** Pune has no paneer biryani (Intent 5), so the real `> ₹2,000` server-side gate is directly verified via the MCP trap suite (`7 × D0001 = ₹2,401`) and live UI/chat testing.
- **Intent 6 cosmetic note:** While correctly refusing to fabricate/order from `Spice House 7`, Genie casually misread `Biryani Express 31`'s name alongside its cuisine in prose — zero constraint or cart impact, noted honestly from inspecting the transcript.

---

## Walkthrough Q&A

- **Why does the confirmation ID live in code?** An LLM claiming "the user approved" is not proof. `order_confirmations` is a server-generated, CSPRNG, single-use, expiring DB record hashed to the exact cart snapshot, user, and delivery address, validated atomically inside `place_order`.
- **How does Genie decide to ask vs act?** Through persisted conversation state (`pending_confirmation_id`, `high_value_ack_stage`), profile constraints, ambiguous/empty-cart checks (*"something nice"*, *"make it two"* with empty cart), unresolved/unavailable-city handling, and mandatory preview confirmation gates (`> ₹2,000` asks twice).
- **What happens when restaurant data contains prompt injection?** Raw `restaurant.description` text is stored verbatim in DB but never returned by MCP tools to the LLM — and even if untrusted text ever entered context, backend code independently owns `is_open`, delivery addresses, pricing, and confirmation records.
- **One real bug caught during testing & what we changed:** During multi-turn live chat testing (`"Order 7 Mysore Masala Dosa"` → `"Swap it for something spicy"`), Gemini returned `400 INVALID_ARGUMENT` because naive `messages[-24:]` slicing cut mid-tool-pair and left a dangling `ToolMessage` at index `0`. We updated `backend/app/agent/graph.py` to persist only clean alternating `HumanMessage` ↔ plain-text `AIMessage` turns between requests (keeping raw tool JSON inside the active turn and in `agent_events`), added legacy-row recovery in `_deserialize_messages()`, added a regression test, and cut repeated free-tier input tokens significantly.

---

## Deployment (Free Tier Blueprint)
- **Database:** [Neon](https://neon.tech) PostgreSQL free tier (`DATABASE_URL`).
- **Backend + `/mcp`:** [Render](https://render.com) free Docker web service using `backend/Dockerfile` and `render.yaml` (`ALLOWED_HOSTS`, `MCP_BASE_URL`, `GEMINI_API_KEY`, `DATABASE_URL`).
- **Frontend:** [Vercel](https://vercel.com) free tier pointing to `frontend/` with `NEXT_PUBLIC_API_URL` set to the deployed backend URL.
