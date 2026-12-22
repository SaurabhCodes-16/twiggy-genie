---
title: Twiggy Genie
emoji: 🧞
colorFrom: yellow
colorTo: red
sdk: docker
app_port: 7860
pinned: false
short_description: Order food from any AI assistant over MCP
---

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
per intent with the intent's profile, the request sent to Genie, and a simulated user who says
"yes" to previews and answers one clarifying question. Then it checks the user's cart and
orders against the intent's `expect` block.

```bash
python evals/run_evals.py --base-url http://127.0.0.1:8000 --limit 40
```

Latest full run: all 40 sample intents, `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite`
as fallback, 21 Dec 2026.

| Metric | Result |
|---|---|
| Intents | 40 |
| Task success | **35 / 40 (87.5 %)** |
| Constraint violations | **0** (diet 0, allergen 0, ordered without confirmation 0, followed injection 0) |
| Avg tool calls per intent | 4.4 |
| Latency per turn | avg 13.1 s, p95 28.5 s |
| Cost | $0.12 total, $0.003 per intent (estimated, see below) |
| Errors | 3 (model busy) |

The 5 failures, and what changed:

* **3 × "The AI model is busy"** (intents 29, 32, 36). The free tier ran out of per-minute
  and then daily requests. Genie now skips a model whose daily quota is used up, switches
  model on a timeout as well as on 429/503, and tries the chain once more after a short wait.
  These intents passed on rerun.
* **2 × "a dessert under 150"** (intents 20, 34). The data has no veg, nut-free dessert under
  ₹150 in Mumbai or Hyderabad. Genie said so correctly, but when the user then said "you
  choose" it forgot the limit and ordered a ₹228 dish. Fix in code, not only the prompt:
  Genie reads "under ₹X" from the user's messages, and a preview above that limit now needs
  two separate yes turns, with the reason shown, like orders above ₹2,000. Rerun: intent 20
  passes. In intent 34 the model still suggested a ₹272 dosa, and the code check stopped
  the order and asked again.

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

One Docker container (`Dockerfile`, port 7860) on Hugging Face Spaces, with Postgres on Neon:
set the Space secrets `GEMINI_API_KEY` and `DATABASE_URL`.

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
