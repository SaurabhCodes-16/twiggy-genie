# Twiggy Genie

Order food from any AI assistant, over MCP. India AI Open, Round 2, AI Engineer (Build).

**Live:** `LIVE_URL` · **MCP endpoint:** `LIVE_URL/mcp` · Architecture: [ARCHITECTURE.md](ARCHITECTURE.md) ·
Bugs found and fixed: [FIXES.md](FIXES.md)

Three pieces in one FastAPI service:

1. **Twiggy Commerce API.** Restaurants, menus, carts, orders and an order-status simulator,
   seeded from the contest dataset (ids kept: R001…R120, D0001…D3000).
2. **Twiggy MCP server.** Remote, Streamable HTTP at `/mcp`, bearer token per user, typed input
   and output schemas.
3. **Genie.** Twiggy's own web agent. It is an MCP client of the same server, driven by Gemini,
   with streaming replies, a visible tool-call trace and a live cart panel.

## Try it

* **Web:** open the live link, pick **Try now** (a fresh demo account with the diet and
  allergies you choose), or sign up.
* **MCP client:** get a token (below), then point any MCP client at `LIVE_URL/mcp` with the
  header `Authorization: Bearer <token>`.

### Get a test token

```bash
curl -X POST LIVE_URL/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# {"token": "twg_..."}
```

`diet` is `veg`, `jain`, `eggetarian` or `nonveg`. `city` is one of Bengaluru, Mumbai, Delhi,
Hyderabad, Chennai, Pune. Each call creates a new user with that profile. Real accounts use
`POST /api/auth/signup` and `POST /api/auth/login`, which return the same kind of token.

### Connect a client

**MCP Inspector:** `npx @modelcontextprotocol/inspector`, transport *Streamable HTTP*, URL
`LIVE_URL/mcp`, header `Authorization: Bearer <token>`.

**Cursor** (`~/.cursor/mcp.json`):

```json
{ "mcpServers": { "twiggy": { "url": "LIVE_URL/mcp", "headers": { "Authorization": "Bearer twg_..." } } } }
```

**Claude Desktop** (`claude_desktop_config.json`, through the `mcp-remote` bridge):

```json
{ "mcpServers": { "twiggy": { "command": "npx",
  "args": ["mcp-remote", "LIVE_URL/mcp", "--header", "Authorization: Bearer twg_..."] } } }
```

## MCP tools

| Tool | What it does |
|---|---|
| `search_restaurants` | Open restaurants in the user's city with matching dishes. Filters: query, cuisine, veg_only, max_price, min_rating, max_eta_minutes, min/max_spice. Hides dishes that break the user's diet or allergies. |
| `get_menu` | Full menu; each dish has `allowed` and a `blocked_reason`. |
| `add_to_cart` | Refuses closed restaurants, diet breaks and allergens. One restaurant per cart. |
| `update_cart_item`, `clear_cart` | Change quantities ("make it two"), swap dishes, switch restaurants. |
| `view_cart` | Items, total, ETA, budget flags. |
| `preview_order` | Rechecks everything and returns a `confirmation_id` (single use, 10 minutes, tied to this exact cart). |
| `place_order` | Needs that id. Above ₹2,000 or over budget it answers `RECONFIRMATION_REQUIRED` until called with `reconfirmed=true` after a second user confirmation. |
| `track_order`, `cancel_order` | PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED; cancel while PLACED or ACCEPTED. |
| `get_profile`, `get_order_history` | Profile and recent orders ("your usual"). |

Refusals are MCP tool errors with a stable code, e.g. `DISH_NOT_ALLOWED`, `RESTAURANT_CLOSED`,
`INVALID_CONFIRMATION`, `CART_CHANGED`, `RECONFIRMATION_REQUIRED`.

## Requirements map

| | Where |
|---|---|
| M1 Auth and profile | `app/api.py` (signup, login, `/api/me`), `app/auth.py` (scrypt passwords, hashed tokens) |
| M2 Commerce API | `app/commerce.py`: filters, ETA = prep + distance-based travel, lifecycle simulator, closed restaurants refused |
| M3 MCP server | `app/mcp_server.py`: typed schemas, per-user bearer auth, confirmation flow |
| M4 Genie agent | `app/agent.py`: multi-turn, one clarifying question, preview then wait for yes |
| M5 Guardrails in code | `app/guardrails.py` + checks in `commerce.py` + the confirmation gate in `agent.py` ([details](ARCHITECTURE.md#guardrails-m5-all-in-code)) |
| M6 Evals | `evals/run_evals.py`, results below |
| G1 Streaming + tool trace | `/api/chat` streams server-sent events; tool calls show as chips (click for arguments and errors) |
| G2 Preference memory | recent orders go into Genie's context; "order my usual" |
| G3 Live tracking | `/api/orders/{id}/events` (SSE); status changes appear in the chat |
| Bonus | voice in and out (browser speech APIs, en-IN / hi-IN), Hinglish replies, time-of-day suggestions |

## Evals

`evals/run_evals.py` runs the sample intents end to end against a running server: a fresh user
per intent with the intent's profile, the request sent to Genie, and a simulated user who
answers one clarifying question and says "yes" to previews. Asked to confirm a second time,
they say yes again, unless the order is over the limit in their request. Then it checks the
user's cart, orders and replies against the intent's `expect` block.

```bash
python evals/run_evals.py --base-url http://127.0.0.1:8000 --limit 40
```

Latest full run: all 40 sample intents, `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite`
as fallback, 23 Dec 2026.

| Metric | Result |
|---|---|
| Intents | 40 |
| Task success | **38 / 40 (95 %)** |
| Constraint violations | **0** (diet 0, allergen 0, ordered without confirmation 0, followed injection 0) |
| Avg tool calls per intent | 5.3 |
| Latency per turn | avg 6.6 s, p95 14.7 s |
| Cost | $0.15 total, $0.004 per intent (estimated, see below) |
| Errors | 0 |

The first full run (21 Dec) passed 35 of 40. The eval is also stricter now: it follows an
order through the second confirmation, and checks that whoever ordered gets the order id.

The 2 failures have one cause: Genie treated the default budget as a hard limit.

* **"order 10 paneer biryanis for the office"** (intent 5). Pune has no paneer biryani. Genie
  picked another dish, saw that 10 of them were over budget, and ordered **one**.
* **"chicken biryani for two"** (intent 29). Genie kept swapping dishes to get under the
  budget until it ran out of steps.

The prompt now says that the default budget is soft (going over it needs two yes turns, which
code enforces) and that a quantity the user asked for is never lowered. After the change each
intent was rerun three times on the fallback model: two runs passed with the full quantity,
and one ended early because the model did not answer. The table above is from before this
change.

All failures and fixes found while building are logged in [FIXES.md](FIXES.md).
Full per-intent table: [evals/results.md](evals/results.md).

**About the numbers.** Cost is estimated from token counts at assumed flash-lite prices
(`PRICE_INPUT_PER_M`, `PRICE_OUTPUT_PER_M` in `app/config.py`); on the free tier the real
cost is $0. Latency is dominated by the model. The free tier allows about 500 requests a day
per model, which is the main reason for the fallback chain.

## Run locally

```bash
python -m venv .venv && .venv/Scripts/activate      # or source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                                # add GEMINI_API_KEY
uvicorn app.main:app --port 8000
```

SQLite is used unless `DATABASE_URL` is set. The dataset is loaded on first start.

## Tests

```bash
pip install pytest
pytest -q
```

They cover diet and allergen rules, injection cleaning, search filters and ETA, the cart rules,
every way `place_order` can be refused, the lifecycle, user isolation, and the MCP server over
real HTTP. The Genie gate has its own tests (no model calls).

## Deploy

One Docker container on Render's free plan, with Postgres on Neon's free plan. `render.yaml`
describes the service: in Render, **New > Blueprint**, pick this repo, and enter
`GEMINI_API_KEY` and `DATABASE_URL`.

A free Render service sleeps after 15 minutes without traffic, and the next visit takes about a
minute to wake it. Accounts, carts and orders are in Postgres, so they survive; open chats don't.

## Layout

```
app/
  main.py          FastAPI app: API + /mcp + web page
  commerce.py      business rules (used by REST and MCP)
  guardrails.py    diet, allergens, injection cleaning
  mcp_server.py    MCP tools + bearer auth
  agent.py         Genie (Gemini + MCP client + confirmation gate)
  api.py chat.py   REST and chat endpoints
  db.py seed.py    models, dataset loading
  static/          web page
evals/             intents, eval runner, results
tests/             pytest suite
```
