"""Genie when the model misbehaves: a scripted model, the real MCP server, no Gemini calls."""

import asyncio
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types

from app import agent
from app.agent import Conversation, Genie
from tests.test_mcp_and_api import eval_token

DOWN = httpx.ReadTimeout("the model stopped answering")


def text(t):
    return types.Part(text=t)


def call(name, **args):
    return types.Part(function_call=types.FunctionCall(name=name, args=args))


class ScriptedModel:
    """Each model call plays the next script: a list of parts, or errors to raise at that point."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.aio = SimpleNamespace(models=self)

    async def generate_content_stream(self, **_):
        script = self.scripts.pop(0)

        async def chunks():
            for step in script:
                if isinstance(step, Exception):
                    raise step
                yield SimpleNamespace(usage_metadata=None, candidates=[
                    SimpleNamespace(content=SimpleNamespace(parts=[step]))])

        return chunks()


def play(token, conv, message, *scripts):
    genie = Genie()
    genie._client = ScriptedModel(*scripts)

    async def run():
        return [e async for e in genie.run_turn(conv, token, message)]

    events = asyncio.run(run())
    shown = ""  # what the web page shows at the end of the turn
    for e in events:
        if e["type"] == "text":
            shown += e["delta"]
        elif e["type"] == "text_reset":
            shown = e["text"]
    return events, shown


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def instant(_):
        pass

    # Only the agent's own view of asyncio: the test server needs the real one.
    monkeypatch.setattr(agent, "asyncio", SimpleNamespace(sleep=instant, TimeoutError=TimeoutError))


@pytest.fixture
def previewed(server):
    """A user looking at a preview, so that a yes orders it."""
    token = eval_token(server)
    conv = Conversation(id="c", user_id=1)
    headers = {"Authorization": f"Bearer {token}"}
    found = httpx.get(f"{server}/api/restaurants", params={"max_price": 300}, headers=headers).json()
    dish = found["restaurants"][0]["matching_dishes"][0]["id"]
    play(token, conv, "order something", [call("add_to_cart", dish_id=dish), call("preview_order")],
         [text("Shall I place this order?")])
    assert conv.pending
    return token, conv


def order_id(events):
    return next(e["order"]["order_id"] for e in events if e["type"] == "order")


PLACE = [call("place_order", confirmation_id="x")]


def test_model_that_dies_mid_reply_is_replaced(server):
    conv = Conversation(id="c", user_id=1)
    _, shown = play(eval_token(server), conv, "hi", [text("I would love to"), DOWN], [text("Hello!")])
    assert shown == "Hello!"
    assert [c.parts[0].text for c in conv.history] == ["hi", "Hello!"]


def test_tool_calls_of_an_unfinished_response_do_not_run(server):
    conv = Conversation(id="c", user_id=1)
    events, _ = play(eval_token(server), conv, "hi", [call("view_cart"), DOWN], [text("Hello!")])
    assert not [e for e in events if e["type"] == "tool_call"]


JSON_SCRAP = '000005Z","restaurant_id":"R076","status":"PLACED","timeline":[{"done":true}],"total":572}'


@pytest.mark.parametrize("reply, good", [
    ("Hello! What would you like to eat?", True),
    ("Done!", True),
    ("ठीक है, ऑर्डर कर दिया।", True),
    ("Your order is placed.\n\n- **Order ID:** ord_q-Wi6FZk3XAe\n- **Total:** ₹184", True),
    ('I looked for "Spice House 7": nothing by that name in Bengaluru.', True),
    ("", False),
    ("\t쎈", False),
    ("00\n", False),                     # eval of 21 Dec, intent 12
    ("/data", False),                    # eval of 25 Dec, intent 28
    ("_id:ord_q-Wi6FZk3XAe_", False),    # intent 26
    (JSON_SCRAP, False),                 # intent 22
])
def test_looks_broken(reply, good):
    assert agent.looks_broken(reply) is not good


@pytest.mark.parametrize("scrap", [[text("/data")], [text(JSON_SCRAP)], []])
def test_an_unreadable_reply_is_asked_for_again(server, scrap):
    conv = Conversation(id="c", user_id=1)
    events, shown = play(eval_token(server), conv, "a veg dinner", [call("search_restaurants", veg_only=True)],
                         scrap, [text("How about a Masala Dosa?")])
    assert shown == "How about a Masala Dosa?"
    assert conv.history[-1].parts[0].text == shown  # the scrap is not kept in the chat either
    assert len([e for e in events if e["type"] == "tool_call"]) == 1  # the search did not run twice


def test_two_unreadable_replies_end_with_an_apology(server):
    conv = Conversation(id="c", user_id=1)
    _, shown = play(eval_token(server), conv, "hi", [text("/data")], [text("/data")])
    assert shown == agent.LOST_REPLY
    assert [c.parts[0].text for c in conv.history] == ["hi", agent.LOST_REPLY]  # the chat can go on
    _, shown = play(eval_token(server), conv, "hi", [text("Hello!")])
    assert shown == "Hello!"


def test_saying_nothing_more_after_a_real_sentence_is_fine(server):
    conv = Conversation(id="c", user_id=1)
    _, shown = play(eval_token(server), conv, "what is in my cart",
                    [text("Your cart is empty. What would you like?"), call("view_cart")], [])
    assert shown == "Your cart is empty. What would you like?"


@pytest.mark.parametrize("scrap", ["\t쎈", JSON_SCRAP, "/data"])
def test_a_placed_order_is_confirmed_when_the_reply_is_garbage(previewed, scrap):
    events, shown = play(*previewed, "yes", PLACE, [text(scrap)])
    assert shown.startswith("Your order is placed.") and order_id(events) in shown
    assert previewed[1].history[-1].parts[0].text == shown


def test_a_placed_order_is_confirmed_when_every_model_fails(previewed):
    events, shown = play(*previewed, "yes", PLACE, *[[text("Your or"), DOWN]] * 4)
    assert order_id(events) in shown and "Your or " not in shown
    assert previewed[1].history[-1].role == "model"  # the chat can go on


def test_a_good_reply_without_the_order_id_is_kept(previewed):
    events, shown = play(*previewed, "yes", PLACE, [text("Order ho gaya, khana raste mein hai!")])
    assert shown.startswith("Order ho gaya") and order_id(events) in shown


def echo(monkeypatch, reply):
    """The order id is random, so this model takes it from the tool result: `reply` % id."""

    class Echo(ScriptedModel):
        async def generate_content_stream(self, contents, **kw):
            if len(self.scripts) == 1:
                self.scripts[0] = [text(reply % contents[-1].parts[0].function_response.response["order_id"])]
            return await super().generate_content_stream(**kw)

    monkeypatch.setattr(sys.modules[__name__], "ScriptedModel", Echo)


def test_a_reply_with_the_order_id_is_left_alone(previewed, monkeypatch):
    monkeypatch.setattr(agent, "order_note", lambda _: pytest.fail("not needed"))
    echo(monkeypatch, "Done: %s")
    events, shown = play(*previewed, "yes", PLACE, [])
    assert shown == "Done: " + order_id(events)


def test_a_scrap_with_the_order_id_in_it_is_still_replaced(previewed, monkeypatch):
    echo(monkeypatch, "_id:%s_")  # eval of 25 Dec, intent 26: the old check saw the id and was content
    events, shown = play(*previewed, "yes", PLACE, [])
    assert shown.startswith("Your order is placed.") and order_id(events) in shown and "_id:" not in shown


def test_waits_for_the_minute_limit_when_no_model_has_quota(server, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        monkeypatch.setattr(agent, "_exhausted_until", {})  # the minute has passed

    monkeypatch.setattr(agent, "asyncio", SimpleNamespace(sleep=sleep))
    chain = [agent.GEMINI_MODEL, *agent.GEMINI_FALLBACK_MODELS]
    monkeypatch.setattr(agent, "_exhausted_until", {m: time.time() + 20 + i for i, m in enumerate(chain)})
    events, shown = play(eval_token(server), Conversation(id="c", user_id=1), "hi", [text("Hello!")])
    assert shown == "Hello!"
    assert [e for e in events if e["type"] == "notice"]  # the user is told why it takes so long
    assert len(waits) == 1 and 15 < waits[0] <= 20  # until the first one is back, not the last


OVER_LIMIT = genai_errors.ClientError(429, {"error": {"message": "PerMinute 'retryDelay': '30s'"}})
OVERLOADED = genai_errors.ServerError(503, {"error": {"message": "high demand"}})


@pytest.mark.parametrize("known, scripts", [
    (True, [[OVERLOADED]]),                 # we knew about the limit, so only the fallback was asked
    (False, [[OVER_LIMIT], [OVERLOADED]]),  # the limit is reached in this very turn
])
def test_waits_for_the_main_model_when_the_fallback_fails(server, monkeypatch, known, scripts):
    now = [1000.0]
    asked = []

    async def sleep(seconds):
        now[0] += seconds - 0.02  # a real sleep may end a little early

    class Recorder(ScriptedModel):
        async def generate_content_stream(self, model, **kw):
            asked.append(model)
            return await super().generate_content_stream(**kw)

    monkeypatch.setattr(sys.modules[__name__], "ScriptedModel", Recorder)
    monkeypatch.setattr(agent, "asyncio", SimpleNamespace(sleep=sleep, TimeoutError=TimeoutError))
    monkeypatch.setattr(agent, "time", SimpleNamespace(time=lambda: now[0], perf_counter=time.perf_counter))
    monkeypatch.setattr(agent, "_exhausted_until", {agent.GEMINI_MODEL: now[0] + 30} if known else {})
    _, shown = play(eval_token(server), Conversation(id="c", user_id=1), "hi", *scripts, [text("Hello!")])
    assert shown == "Hello!"
    assert asked[-1] == agent.GEMINI_MODEL and 25 < now[0] - 1000 < 35
