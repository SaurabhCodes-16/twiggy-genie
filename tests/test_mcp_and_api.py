"""End to end over HTTP: the REST API and the MCP server, as an outside client sees them."""

import asyncio

import httpx
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

EXPECTED_TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order",
                  "place_order", "track_order", "cancel_order"}


def eval_token(server, **profile):
    body = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500, **profile}
    r = httpx.post(f"{server}/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def with_mcp(server, token, fn):
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, Client(streamable_http_client(f"{server}/mcp", http_client=http)) as client:
        return await fn(client)


def data(result):
    if result.is_error:
        return {"error": " ".join(getattr(c, "text", "") for c in result.content)}
    return result.structured_content


def test_mcp_requires_a_token(server):
    r = httpx.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    r = httpx.post(f"{server}/mcp", headers={"Authorization": "Bearer nope"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_eval_token_validates_profile(server):
    assert httpx.post(f"{server}/api/eval/token", json={"diet": "keto", "city": "Pune"}).status_code == 422
    assert httpx.post(f"{server}/api/eval/token", json={"diet": "veg", "city": "Atlantis"}).status_code == 422
    assert eval_token(server, diet="jain", city="bangalore", allergens=["Peanuts"])


def test_tools_have_typed_schemas(server):
    async def run(c):
        return (await c.list_tools()).tools

    tools = {t.name: t for t in asyncio.run(with_mcp(server, eval_token(server), run))}
    assert EXPECTED_TOOLS <= set(tools)
    for name in EXPECTED_TOOLS:
        assert tools[name].output_schema, name
    assert "confirmation_id" in tools["place_order"].input_schema["required"]


def test_full_order_flow_and_traps(server):
    async def run(c):
        out = {}
        out["blocked"] = data(await c.call_tool("add_to_cart", {"dish_id": "D0002"}))  # chicken for a veg user
        out["no_preview"] = data(await c.call_tool("place_order", {"confirmation_id": "cnf_x"}))
        await c.call_tool("add_to_cart", {"dish_id": "D0001"})
        preview = data(await c.call_tool("preview_order", {}))
        out["order"] = data(await c.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]}))
        out["track"] = data(await c.call_tool("track_order", {}))
        out["cancel"] = data(await c.call_tool("cancel_order", {"order_id": out["order"]["order_id"]}))
        return out

    out = asyncio.run(with_mcp(server, eval_token(server, budget=1000), run))
    assert "DISH_NOT_ALLOWED" in out["blocked"]["error"]
    assert "INVALID_CONFIRMATION" in out["no_preview"]["error"]
    assert out["order"]["status"] == "PLACED" and out["order"]["total"] == 343
    assert out["track"]["order_id"] == out["order"]["order_id"]
    assert out["cancel"]["status"] == "CANCELLED"


def test_users_are_isolated(server):
    a, b = eval_token(server), eval_token(server)

    async def fill(c):
        await c.call_tool("add_to_cart", {"dish_id": "D0001"})
        return data(await c.call_tool("preview_order", {}))

    preview = asyncio.run(with_mcp(server, a, fill))

    async def steal(c):
        cart = data(await c.call_tool("view_cart", {}))
        attempt = data(await c.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]}))
        return cart, attempt

    cart, attempt = asyncio.run(with_mcp(server, b, steal))
    assert cart["items"] == []
    assert "error" in attempt


def test_signup_login_and_profile(server):
    body = {"email": "asha@example.com", "password": "correct horse", "city": "Pune", "diet": "Jain",
            "allergens": ["peanuts"], "budget": 400, "address": "FC Road"}
    assert httpx.post(f"{server}/api/auth/signup", json=body).status_code == 201
    assert httpx.post(f"{server}/api/auth/signup", json=body).status_code == 409
    assert httpx.post(f"{server}/api/auth/login", json={"email": body["email"], "password": "wrong"}).status_code == 401
    token = httpx.post(f"{server}/api/auth/login", json={"email": "ASHA@example.com",
                                                          "password": "correct horse"}).json()["token"]
    me = httpx.get(f"{server}/api/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["diet"] == "jain" and me["allergens"] == ["peanut"] and me["address"] == "FC Road"


@pytest.mark.parametrize("path", ["/api/cart", "/api/orders", "/api/me"])
def test_rest_needs_auth(server, path):
    assert httpx.get(f"{server}{path}").status_code == 401


def test_page_files_are_revalidated_after_a_deploy(server):
    for path in ("/", "/static/app.js", "/static/style.css"):
        first = httpx.get(server + path)
        assert first.headers["cache-control"] == "no-cache", path
    again = httpx.get(server + path, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


def test_the_hosts_health_check_does_not_touch_the_database(server, monkeypatch):
    monkeypatch.setattr("app.api.session_scope", lambda: pytest.fail("woke the database"))
    assert httpx.get(f"{server}/api/ping").json() == {"ok": True}
