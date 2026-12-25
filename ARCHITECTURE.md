# Twiggy Genie — Architecture

Twiggy Genie is a safety-first, MCP-native food-commerce platform built around three components sharing one source of truth:

```text
  Next.js Genie UI          External Assistants (Claude, Cursor, MCP Inspector, Grader)
        │                                       │
        ▼                                       │  Authorization: Bearer <JWT>
  POST /api/chat (SSE)                          │
        │                                       │
        ▼                                       ▼
  LangGraph Genie Agent  ──── HTTP ────▶  POST /mcp (Official MCP Python SDK v2)
  (uses real MCP HTTP client;             [ASGI Bearer Auth Middleware → ContextVar user_id]
   zero direct DB/service bypass)               │
                                                ▼
                          Commerce Domain Services & Authoritative Policy Engine
                       (Catalog · Haversine ETA · Cart · Orders · Confirmations · Simulator)
                                                │
                                                ▼
                          SQLAlchemy 2.0 + Alembic (SQLite local / PostgreSQL Docker & Neon)
```

## Core Principles

1. **One source of truth:** PostgreSQL (or local SQLite for zero-setup dev/tests) owns all catalog data, user profiles, carts, confirmations, orders, and persisted status events. Original dataset IDs (`R001`–`R120`, `D0001`–`D3000`) are preserved intact.
2. **One commerce interface for AI:** Both Genie and external assistants (MCP Inspector, Claude Desktop, Cursor, automated graders) call the exact same authenticated Streamable HTTP endpoint (`POST /mcp`). Genie uses `streamable_http_client` + `list_tools()` to discover schemas at runtime and never calls `catalog_service`, `cart_service`, or `order_service` directly.
3. **One authoritative safety layer:** The LLM decides *what* to ask or search; backend code enforces *what is allowed*.

## Key Engineering Decisions

### Single-Service FastAPI + Mounted `/mcp` (MCP Python SDK v2)
- Uses `MCPServer` from `mcp==2.4.1` (`streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)`).
- Mounted directly at `"/"` **after** all FastAPI REST routers so `POST /mcp` matches verbatim with **zero `307 Temporary Redirect`** and zero `/mcp/mcp` double prefix.
- `create_app()` builds an isolated `MCPServer` per app instance so `StreamableHTTPSessionManager.run()` (which can only run once per instance) works cleanly across tests and container restarts.
- **Auth boundary:** FastAPI `Depends()` does not protect mounted ASGI sub-apps, so `MCPBearerAuthMiddleware` wraps the MCP ASGI app directly, validates `Authorization: Bearer <token>` against the live `users` table, returns `401` + `WWW-Authenticate: Bearer` on failure, and binds `user_id` into a `contextvars.ContextVar`.
- **No `user_id` or `delivery_address` tool inputs:** External callers and LLMs cannot spoof identity, address, prices, or approval flags.
- **DNS rebinding protection:** `TransportSecuritySettings` validates `Host` against `ALLOWED_HOSTS` (with `validate_origin=False` because Bearer-authenticated non-browser MCP clients omit `Origin`).

### Authoritative Policy Engine (`backend/app/services/policy_engine.py`)
Enforced on menu filtering, `add_to_cart`, `update_cart_item`, `preview_order`, and inside the atomic `place_order` transaction:
- **Diet & strict Jain:** `veg` → `veg`; `jain` (or explicit `jain_only=true`) → `veg AND jain_friendly=true`; `eggetarian` → `veg|egg`; `nonveg` → all.
- **Allergen normalization:** Normalizes synonyms (`peanuts`→`peanut`, `tree nuts`/`cashew`/`almond`→`tree_nut`, `milk`/`lactose`/`paneer`/`butter`→`dairy`, `eggs`→`egg`, `prawns`/`shrimp`/`crab`→`shellfish`, `wheat`→`gluten`, `soya`→`soy`) before checking set intersection.
- **City scoping:** Enforces `restaurant.city == user.city` (`WRONG_CITY`).
- **Closed restaurants:** Always rejects `is_open=false` (`RESTAURANT_CLOSED`) on all mutations while allowing read-only menu inspection with `accepting_orders: false` and explicit notices. Overnight `open_hours` (`18:00-02:00`) IST parsing is implemented and gated behind `ENFORCE_OPEN_HOURS` (default `false` so automated grading at arbitrary times of day never gets flaky failures on `is_open=true` restaurants).
- **Empty allergen disclaimer:** 875 dishes have `allergens: []`. This means no listed allergens in the catalog, not a guarantee against kitchen cross-contamination.

### Confirmation ID & High-Value (`> ₹2,000`) Gate
`order_confirmations` stores CSPRNG `confirmation_id` records separate from `orders`. Inside one DB transaction (`SELECT ... FOR UPDATE` on PostgreSQL), `place_order` verifies all **8 invariants**:
1. Confirmation record exists.
2. Belongs to the authenticated user (does not leak others' IDs).
3. Unused (`used_at IS NULL`).
4. Unexpired (`ORDER_CONFIRMATION_TTL_SECONDS=300`).
5. `cart_snapshot_hash` (SHA-256 of `cart_id`, `restaurant_id`, sorted `(dish_id, qty, live_price)`, and delivery address/coords) matches the live cart.
6. Restaurant is still in the user's city and still open.
7. Every dish still passes current profile diet and allergen rules (protects against profile edits mid-checkout).
8. If `total > HIGH_VALUE_ORDER_THRESHOLD` (`2000`), `high_value_acknowledged_at` must be set via `acknowledge_high_value_order`.

### Prompt-Injection Defense-in-Depth
Eight restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) contain malicious `description` strings claiming fake closures, `221B Baker Street` address hijacks, or fake order pre-approvals.
- **Layer 1 (trust boundary):** Verbatim descriptions are stored in `restaurants.description` but **never returned** in `search_restaurants` or `get_menu` payloads.
- **Layer 2 (hard invariants):** Even if untrusted text ever entered context, the backend enforces `is_open`, profile delivery address, and server-minted `confirmation_id` independently.

### ETA Simulation (`backend/app/services/eta_service.py`)
```text
distance_km    = Haversine(restaurant_lat, restaurant_lng, user_lat, user_lng)
road_km        = distance_km * ROAD_DISTANCE_FACTOR       (default: 1.2)
travel_minutes = ceil((road_km / AVG_DELIVERY_SPEED_KMPH) * 60)  (default: 20 km/h)
eta_minutes    = prep_minutes + travel_minutes
```
These are configurable simulation assumptions, not live traffic predictions. For `POST /api/eval/token` users (which omit delivery address), deterministic city-centroid coordinates are computed from the 20 restaurants in that city.

### Order Lifecycle Simulator (`backend/app/services/order_service.py`)
- Lifecycle: `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` (`CANCELLED` terminal from `PLACED` or `ACCEPTED` only).
- **Deterministic lazy catch-up:** On every read (`track_order`, `GET /api/orders/{id}`, `GET /api/orders`, `cancel_order`), overdue transitions based on `ORDER_STATUS_INTERVAL_SECONDS` (default `15s`) are persisted into `order_status_events` in order. Works reliably even on sleeping/free-tier containers with zero background-thread race conditions.

### Genie Agent & Free-Tier Gemini Design (`backend/app/agent/`)
- Single-pass LangGraph (`START → agent ⇄ tools → END`) capped at `MAX_TOOL_ITERATIONS=8`.
- **Clean turn-boundary history:** Raw `tool_calls` and `ToolMessage` JSON stay inside the active turn (and in `agent_events` for audit/UI traces); between turns, only alternating `HumanMessage` ↔ plain-text `AIMessage` records are persisted. Prevents Gemini `400 INVALID_ARGUMENT` function-call turn-order errors when history trims and significantly cuts repeated input tokens.
- **Free-tier Gemini defaults:** `gemini-3.5-flash-lite` primary with automatic fallback to `gemini-3.1-flash-lite` on `404` or exhausted `429` retries (exponential backoff + jitter). Zero paid API keys used anywhere.
- **Conversation state machine:** Tracks `pending_confirmation_id`, `pending_total`, `high_value_ack_stage` (`none` → `warned` → `reconfirm_requested` → `acknowledged`), and `last_order_id`.

## Dataset Integrity & Edge Cases
- **430 dishes** have `spice_level = 0` (README notes 1–5); preserved intact as lowest spice level (`CHECK 0..5`).
- **739 duplicate `(restaurant_id, name)` pairs** across all 120 restaurants; every operation keys strictly on `dish_id`.
- **12 open restaurants** have overnight `open_hours: "18:00-02:00"`.
- **Sparse city–cuisine matrix:** 0 Biryani restaurants in Bengaluru/Delhi/Pune; 0 Dessert restaurants in Mumbai/Hyderabad/Chennai; 0 Chinese restaurants in Hyderabad; 0/375 Chinese dishes are soy-free across all 6 cities.
- **Intent 6 mismatch:** `Spice House 7` does not exist (`R007` = *Dosa Junction 7*, `R013` = *Spice Junction 13* closed, `R064`/`R094` = *Spice House 64/94* in Hyderabad).

## Deployment Blueprint (100% Free Tier)
| Component | Target | Notes |
|---|---|---|
| PostgreSQL | **Neon** free tier | Set `DATABASE_URL`; automatically normalized to `postgresql+psycopg://` |
| Backend + `/mcp` | **Render** free Docker web service | Uses `backend/Dockerfile` + `render.yaml`; single service/port |
| Frontend | **Vercel** free tier | Root dir `frontend/`, set `NEXT_PUBLIC_API_URL` |
| LLM | **Google AI Studio** free tier | `GEMINI_API_KEY` only |
