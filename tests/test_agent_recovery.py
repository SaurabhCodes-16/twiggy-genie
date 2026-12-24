"""Genie when the model misbehaves: a scripted model, the real MCP server, no Gemini calls."""

import asyncio
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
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


def test_a_placed_order_is_confirmed_when_the_reply_is_garbage(previewed):
    events, shown = play(*previewed, "yes", PLACE, [text("\t쎈")])
    assert order_id(events) in shown and "쎈" not in shown


def test_a_placed_order_is_confirmed_when_every_model_fails(previewed):
    events, shown = play(*previewed, "yes", PLACE, *[[text("Your or"), DOWN]] * 4)
    assert order_id(events) in shown and "Your or " not in shown
    assert previewed[1].history[-1].role == "model"  # the chat can go on


def test_a_good_reply_without_the_order_id_is_kept(previewed):
    events, shown = play(*previewed, "yes", PLACE, [text("Order ho gaya, khana raste mein hai!")])
    assert shown.startswith("Order ho gaya") and order_id(events) in shown


def test_a_reply_with_the_order_id_is_left_alone(previewed, monkeypatch):
    monkeypatch.setattr(agent, "order_note", lambda _: pytest.fail("not needed"))
    token, conv = previewed

    class Echo(ScriptedModel):
        """The id is random, so this model repeats it from the tool result."""

        async def generate_content_stream(self, contents, **kw):
            if len(self.scripts) == 1:
                self.scripts[0] = [text("Done: " + contents[-1].parts[0].function_response.response["order_id"])]
            return await super().generate_content_stream(**kw)

    monkeypatch.setattr(sys.modules[__name__], "ScriptedModel", Echo)
    events, shown = play(token, conv, "yes", PLACE, [])
    assert shown == "Done: " + order_id(events)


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
