"""Demo mode: the demo page's sign-in, the in-process demo backend, the in-memory store and the shared rate limit.

No network: the demo backend is the evals' made-up catalogue behind an httpx.MockTransport.
"""
from __future__ import annotations

import dataclasses

import httpx
import pytest

from agentic.core import auth
from agentic.core.auth import AuthError, authenticate
from agentic.core.config import _auth_mode
from agentic.core.session import kv, ratelimit
from agentic.demo import backend as demo_backend


@pytest.fixture
def demo_settings(monkeypatch):
    def use(**overrides):
        test_settings = dataclasses.replace(auth.settings, **{"auth_mode": "demo", "demo_access_code": "", **overrides})
        monkeypatch.setattr(auth, "settings", test_settings)
        return test_settings
    return use


# ---- sign-in --------------------------------------------------------------------------------------------------

async def test_each_browser_is_its_own_demo_user(demo_settings):
    demo_settings()
    caller = await authenticate({"X-Installation-Id": "b1f2-77", "X-App-Platform": "web"})
    assert caller.user_id == "demo-b1f2-77"
    assert caller.app_headers["X-Installation-Id"] == "b1f2-77"  # the demo backend keys its carts by it
    assert caller.backend_headers()["Authorization"] == "Bearer demo"


async def test_an_unusable_browser_id_is_one_anonymous_user(demo_settings):
    demo_settings()
    for headers in ({}, {"X-Installation-Id": "../../etc"}, {"X-Installation-Id": "x" * 65}):
        caller = await authenticate(headers)
        assert caller.user_id == "demo-anonymous"
        assert caller.app_headers["X-Installation-Id"] == "anonymous"


async def test_the_access_code_gates_the_demo_when_set(demo_settings):
    demo_settings(demo_access_code="open-sesame")
    for headers in ({}, {"X-Demo-Code": "wrong"}):
        with pytest.raises(AuthError) as e:
            await authenticate({"X-Installation-Id": "b1", **headers})
        assert (e.value.status, e.value.code) == (401, "login_required")
    caller = await authenticate({"X-Installation-Id": "b1", "X-Demo-Code": "open-sesame"})
    assert caller.user_id == "demo-b1"


def test_auth_mode_is_checked_at_boot():
    assert _auth_mode(None) == "demo"
    assert _auth_mode(" Supabase ") == "supabase"
    with pytest.raises(ValueError):
        _auth_mode("none")


# ---- the demo backend -----------------------------------------------------------------------------------------

def _client(demo: demo_backend.DemoBackend, browser: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=demo_backend.BASE_URL, transport=httpx.MockTransport(demo.handle),
                             headers={"X-Installation-Id": browser})


async def test_the_flag_gate_lets_demo_users_in():
    async with _client(demo_backend.DemoBackend(), "b1") as client:
        resp = await client.get("/users/me")
    assert resp.json() == {"features": {"assistant_chat": True}}


async def test_search_answers_from_the_made_up_catalogue():
    async with _client(demo_backend.DemoBackend(), "b1") as client:
        resp = await client.post("/customers/events/search", json={"citySlug": "hyderabad", "page": 0, "size": 10})
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert rows and all(row.get("title") for row in rows)


async def test_each_browser_gets_its_own_cart():
    demo = demo_backend.DemoBackend()
    demo.backend_for("b1").carts["event-1"] = {"id": "cart-1", "eventId": "event-1"}
    async with _client(demo, "b1") as mine, _client(demo, "b2") as theirs:
        assert (await mine.get("/customers/cart", params={"eventId": "event-1"})).status_code == 200
        assert (await theirs.get("/customers/cart", params={"eventId": "event-1"})).status_code == 404


def test_the_oldest_browsers_are_dropped_past_the_cap(monkeypatch):
    monkeypatch.setattr(demo_backend, "_MAX_USERS", 2)
    demo = demo_backend.DemoBackend()
    first = demo.backend_for("b1")
    demo.backend_for("b2")
    demo.backend_for("b3")
    assert demo.backend_for("b1") is not first  # b1 was dropped, so it starts over


# ---- the in-memory store --------------------------------------------------------------------------------------

async def test_the_memory_store_keeps_redis_semantics(monkeypatch):
    store = kv.MemoryStore()
    now = [1000.0]
    monkeypatch.setattr(kv.time, "monotonic", lambda: now[0])
    assert await store.get("k") is None
    await store.set("k", "v", ex=10)
    assert await store.get("k") == "v"
    assert await store.incr("n") == 1 and await store.incr("n") == 2
    assert await store.expire("n", 5) is True
    assert await store.incr("n") == 3  # INCR keeps the TTL
    now[0] += 6
    assert await store.get("n") is None and await store.get("k") == "v"
    now[0] += 5
    assert await store.get("k") is None
    assert await store.expire("missing", 5) is False


def test_no_redis_url_means_the_one_in_process_store():
    assert kv.connect("") is kv.connect("")
    assert isinstance(kv.connect(""), kv.MemoryStore)


# ---- the shared demo rate limit -------------------------------------------------------------------------------

async def test_demo_turns_share_one_window_across_browsers(monkeypatch):
    monkeypatch.setattr(ratelimit, "_pool", kv.MemoryStore())
    monkeypatch.setattr(ratelimit, "settings", dataclasses.replace(
        ratelimit.settings, auth_mode="demo", rate_limit_per_minute=30, demo_global_per_minute=3))
    allowed = [await ratelimit.check(f"demo-b{i}") for i in range(5)]  # five new browsers, one turn each
    assert allowed == [True, True, True, False, False]


async def test_signed_in_users_have_no_shared_window(monkeypatch):
    monkeypatch.setattr(ratelimit, "_pool", kv.MemoryStore())
    monkeypatch.setattr(ratelimit, "settings", dataclasses.replace(
        ratelimit.settings, auth_mode="supabase", rate_limit_per_minute=30, demo_global_per_minute=3))
    assert all([await ratelimit.check(f"user-{i}") for i in range(5)])
