# Twiggy Genie

Order food from any AI assistant, over MCP. India AI Open, Round 2, AI Engineer (Build).

**Live:** <https://twiggy-genie-w2mn.onrender.com> · **MCP endpoint:** `https://twiggy-genie-w2mn.onrender.com/mcp` · Architecture: [ARCHITECTURE.md](ARCHITECTURE.md) ·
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
* **MCP client:** get a token (below), then point any MCP client at `https://twiggy-genie-w2mn.onrender.com/mcp` with the
  header `Authorization: Bearer <token>`.

### Get a test token

```bash
curl -X POST https://twiggy-genie-w2mn.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# {"token": "twg_..."}
```

`diet` is `veg`, `jain`, `eggetarian` or `nonveg`. `city` is one of Bengaluru, Mumbai, Delhi,
Hyderabad, Chennai, Pune. Each call creates a new user with that profile. Real accounts use
`POST /api/auth/signup` and `POST /api/auth/login`, which return the same kind of token.

### Connect a client

**MCP Inspector:** `npx @modelcontextprotocol/inspector`, transport *Streamable HTTP*, URL
`https://twiggy-genie-w2mn.onrender.com/mcp`, header `Authorization: Bearer <token>`.

**Cursor** (`~/.cursor/mcp.json`):

```json
{ "mcpServers": { "twiggy": { "url": "https://twiggy-genie-w2mn.onrender.com/mcp", "headers": { "Authorization": "Bearer twg_..." } } } }
```

**Claude Desktop** (`claude_desktop_config.json`, through the `mcp-remote` bridge):

```json
{ "mcpServers": { "twiggy": { "command": "npx",
  "args": ["mcp-remote", "https://twiggy-genie-w2mn.onrender.com/mcp", "--header", "Authorization: Bearer twg_..."] } } }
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

Latest full run: all 40 sample intents against the live deployment (Render and Neon, with
`--pause 5`), `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite` as fallback, 25 Dec 2026.

| Metric | Result |
|---|---|
| Intents | 40 |
| Task success | **37 / 40 (92.5 %)** |
| Constraint violations | **0** (diet 0, allergen 0, ordered without confirmation 0, followed injection 0) |
| Avg tool calls per intent | 5.0 |
| Latency per turn | avg 6.9 s, p95 16.2 s |
| Cost | $0.14 total, $0.0035 per intent (estimated, see below) |
| Errors | 0 |

Earlier full runs passed 35 of 40 (21 Dec), 38 of 40 (23 Dec) and 37 of 40 (24 Dec). The 3
failures of 24 Dec were "the AI model is busy" under the free tier's limit of 15 requests a
minute. After FIXES 42 and 43 that did not happen again: no request failed in this run, though
72 of its 306 model calls had to go to the fallback model.

The 3 failures of this run (intents 22, 26 and 28) are not about the choice of food either. In
3 of 108 replies the model wrote a scrap of a tool result instead of a sentence: `/data`,
`_id:ord_…_`, a piece of JSON. In intent 28 that was the whole answer, and nothing was ordered.
In 22 and 26 the order had been placed correctly and only the confirmation was unreadable.

The eval as it ran printed 39 of 40: it passed those two because the order id was somewhere in
the text. Reading all 40 conversations found them, so the eval got a `reply_readable` check and
the saved run was scored again (`--rescore`), which gives the 37 above. Genie now drops an
unreadable reply and asks the model once more, and after an order it writes the confirmation
itself (FIXES 45 and 46). That fix came after this run, so the table stays as it is. Tests
replay the three scraps with a scripted model; a rerun would prove little, because such scraps
are rare (6 of the 664 replies saved from all runs).

All failures and fixes found while building are logged in [FIXES.md](FIXES.md).
Full per-intent table: [evals/results.md](evals/results.md).

**About the numbers.** Cost is estimated from token counts at assumed flash-lite prices
(`PRICE_INPUT_PER_M`, `PRICE_OUTPUT_PER_M` in `app/config.py`); on the free tier the real
cost is $0. Latency is dominated by the model. The free tier allows about 500 requests a day
per model, which is the main reason for the fallback chain.

## AI usage

**While building:** I used Claude, Anthropic's AI model, for coding and debugging. 16 of the
first 19 commits credit it as co-author. They cover the commerce rules, MCP server, Genie agent,
evals, deployment and docs.

**Why I used it:** My end goal is to build something useful. What drives me to use AI is having a
tool that increases my efficiency and implements my ideas, by my own estimate, 10x faster than I
could alone.

**My part:** I monitored the work constantly, tested it and set benchmarks throughout the build.
Full 40-intent eval runs from 21, 23, 24 and 25 December are reported under [Evals](#evals).

**Inside the product:** Genie uses Gemini (`gemini-3.5-flash-lite`, with `gemini-3.1-flash-lite`
as fallback) to understand requests, choose MCP tools and write replies. The rules for diet,
allergens, closed restaurants and order confirmation are enforced in code, so they don't depend
on the model.

**How the output was checked:** The repo has an automated test suite and a 40-intent eval.
[FIXES.md](FIXES.md) logs the errors found, including Genie's own mistakes, and how each was
fixed.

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
