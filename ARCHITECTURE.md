# Architecture

Twiggy Genie is one Python service with three parts that share one database:

```
                 ┌──────────────────────── one FastAPI app (one container) ────────────────────────┐
 Browser ──────► │  /            web page (static HTML + JS)                                       │
   │             │  /api/...     REST: auth, profile, eval token, cart, orders, SSE tracking        │
   │  SSE chat   │  /api/chat    Genie agent ──(MCP client, user's bearer token)──┐               │
   └───────────► │                                                                 ▼               │
 Claude Desktop, │  /mcp         MCP server (Streamable HTTP) ──► commerce.py ──► SQLAlchemy ──► DB│
 Cursor, Inspector ─────────────►  bearer token checked per request     (all business rules)       │
                 └──────────────────────────────────────────────────────────────────────────────────┘
                                         Gemini API ◄── Genie (function calling)
```

## Modules

| File | Job |
|---|---|
| `app/commerce.py` | Every business rule: search filters, ETA, menus, cart, preview → place, simulator, cancel. REST and MCP both call it. |
| `app/guardrails.py` | Diet and allergen checks, allergen-name normalisation, prompt-injection cleaning. |
| `app/mcp_server.py` | The MCP tools (typed inputs with `Field` constraints, pydantic outputs → output schemas), bearer-token gate. |
| `app/agent.py` | Genie: Gemini function-calling loop over the MCP tools, plus the confirmation gate. |
| `app/api.py`, `app/chat.py` | REST endpoints, `/api/eval/token`, order tracking SSE, chat SSE. |
| `app/db.py`, `app/seed.py` | Models and seeding from the contest dataset (ids kept as given). |
| `app/static/` | The web page: chat with a tool-call trace, live cart, tracking, voice in/out. |
| `evals/run_evals.py` | Runs the sample intents end to end and scores them. |

## Data model

`restaurants` and `dishes` come from the dataset. Per user: `users` (profile: city, address,
lat/lng, diet, allergens, budget), `auth_tokens` (SHA-256 of each token, never the token),
`cart_items` (one cart per user, one restaurant per cart), `confirmations` and `orders`
(an order stores a snapshot of its items and prices, so later menu changes don't rewrite history).

Every cart, confirmation and order row has a `user_id`, and every query filters on the user
resolved from the bearer token. No tool takes a user id as input, so a client can't ask for
someone else's data.

## The order flow

```
add_to_cart ──► preview_order ──► (user sees it, says yes) ──► place_order(confirmation_id)
                    │                                               │
                    └─ creates a confirmation:                      └─ checks, in code:
                       user, SHA-256 of the cart, total,               id exists and belongs to this user
                       needs_reconfirmation, expires in 10 min         not used, not expired
                                                                       cart unchanged since the preview
                                                                       every item still allowed, restaurant open
                                                                       if needs_reconfirmation: reconfirmed=true
                                                                       then marks it used (atomic UPDATE)
```

`needs_reconfirmation` is set when the total is above ₹2,000 or above the user's budget.

### Why the confirmation id lives in code

A prompt can say "ask before ordering", but a model can skip it, misread a "yes", or be talked
out of it by injected text. The confirmation id makes the rule structural: `place_order` cannot
succeed unless `preview_order` ran first for exactly this cart, so whatever was ordered is
exactly what was shown. It is tied to the user, single-use (two parallel calls can't both
win), and short-lived. This holds for every client, not just Genie.

The server can't know if a human said yes inside Claude Desktop; that client asks the human
before each tool call. Genie can know, so it adds a second gate in `agent.py`:

* `place_order` runs only if the preview was shown in an **earlier** turn and the user's
  **latest** message is a clear yes (`is_yes`: "yes", "ok", "haan", "go ahead"..., but not
  "yes but...", "ok wait").
* Genie fills in the confirmation id of the preview the user actually saw.
* The model never sees the `reconfirmed` parameter. Code sets it only when the user said yes
  to the open preview in **two separate turns** (`Pending.yes_turns`). Yes turns are recorded
  when the message arrives, so a yes still counts if the model chose to ask again instead of
  calling `place_order` (an eval found exactly that: users had to say yes three times).
* Besides the server's reasons (above ₹2,000, over budget), Genie adds one of its own: a total
  above the "under ₹X" the user stated in this chat (`price_cap`). The model once forgot such a
  limit after "you choose"; now crossing it needs the same two yes turns.

## Guardrails (M5), all in code

| Risk | Where it is stopped |
|---|---|
| Dish breaks diet (veg, Jain, eggetarian) | `dish_problems` in `add_to_cart`, again in `preview_order` and `place_order` |
| Dish has an allergen | same; allergen names are normalised ("peanuts", "prawns", "milk" → dataset names) |
| Closed restaurant | `add_to_cart`, `preview_order`, `place_order`; search hides closed ones by default |
| Big order | `needs_reconfirmation` above ₹2,000 or over budget; the agent needs two yes turns |
| Order above the user's own "under ₹X" | Genie's `price_cap` turns it into a two-yes reconfirmation |
| Ordering without consent | confirmation id (server) + yes-detection gate (Genie) |
| Injected restaurant text | `sanitize_text` removes instruction-like sentences before any client sees them; the address only comes from the profile and no tool can change it; restaurant status comes from `is_open`, not text |
| Another user's data | per-request token → user; every query filtered by that user |

Search also hides dishes the user can't eat, so the model rarely even sees them. `get_menu`
shows every dish but marks `allowed: false` with a reason, so the agent can explain a refusal
and offer something else.

## How Genie decides to ask or act

The system prompt gives a simple rule: act when the request names a dish, cuisine, mood or
meal (pick good options and preview them); ask **one** short question when it doesn't
("something nice") or refers to something that doesn't exist ("make it two" with an empty
cart). Ordering itself is never the model's call alone: the gate above decides.

## Other decisions

* **One service.** API, MCP server and web page in one FastAPI app: one deploy, one URL, the
  agent reaches MCP on `127.0.0.1`.
* **Stateless MCP with JSON responses.** Each POST is answered on its own: no session state to
  lose on a restart, works behind proxies. DNS-rebinding protection is off because every request
  needs a bearer token and the public host name differs per deployment.
* **Genie is a real MCP client.** It calls the same tools over HTTP with the user's token, so it
  can't do anything Claude Desktop couldn't.
* **Simulator without a background job.** Status is computed from `placed_at` and the clock:
  PLACED → ACCEPTED (1 min) → PREPARING (2 min) → OUT_FOR_DELIVERY (when prep is done) →
  DELIVERED (at the ETA). `SIM_SPEED` speeds it up for demos.
* **ETA** = dish prep minutes + travel at 20 km/h over the haversine distance from the
  restaurant to the user's address. For a cart: slowest dish + travel.
* **Address.** No geocoding: the user's point is their city's centre (the mean of its
  restaurants); the address text is shown on the order.
* **Open or closed** follows the dataset's `is_open` flag; `open_hours` is shown but not
  enforced, so results don't depend on the time of day the tests run.
* **Totals** are item prices only (no fees), so "under ₹300" is easy to check.
* **Model choice.** `gemini-3.5-flash-lite` with thinking set to `MINIMAL`: tool calling is as
  good as the larger flash model on our intents, at about 1 s per call instead of tens of
  seconds. `_stream` falls back to `GEMINI_FALLBACK_MODELS` on 429, 5xx or a timeout. If a
  model dies mid-reply, a `text_reset` event drops the unfinished text first, so a reply is never
  shown twice; tool calls run only after a response is complete, so none runs twice. A model
  whose free-tier daily quota is used up is skipped until its reset. If every model is at its
  per-minute limit, Genie waits as long as Gemini asks (at most 65 s) and shows a notice. If a
  turn fails anyway, its half-finished history is rolled back so the chat keeps working.
* **A placed order is always confirmed.** If the reply after `place_order` lacks the order id, is
  unreadable, or the model fails at that point, Genie writes the confirmation from the order data.
* **An unreadable reply is not left standing.** About 1 reply in 100 is a scrap of a tool result
  (`/data`, a piece of JSON) instead of a sentence. Genie drops it and asks the model once more;
  if that fails too, it says so and asks the user to send the message again.
* **Search tells the truth about empty results.** When dishes are hidden for diet or
  allergens, search says so in `note` ("2 matching dishes hidden: Veg Manchurian (contains
  soy)…"), so Genie explains the real reason instead of guessing "closed".
* **Conversations** are kept in memory (last 500). A restart loses chat history, but not carts
  or orders, which are in the database.
* **Hosting.** One container on Render, Postgres on Neon, both on free plans. The health check
  (`/api/ping`) does not touch the database, so Neon can sleep and its monthly hours last.

## Limits and next steps

* The free Gemini tier is the bottleneck: 15 requests a minute and 500 a day per model, and a
  message takes 3 to 6. A paid key removes this without code changes.
* Conversation memory is per process; for several replicas it would move to the database or Redis.
* Allergen detection relies on the dataset's allergen lists; unknown allergen names are kept
  and matched literally, never dropped.
* Injection cleaning is pattern-based. It is a second line of defence: the first is that no
  tool lets text change the address, skip confirmation, or mark restaurants closed.
