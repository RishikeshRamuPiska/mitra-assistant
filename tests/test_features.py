"""core.features: the backend's per-customer flags, cached per user (Backend-Service FEATURE_FLAGS_DESIGN.md §8).

No network, no Redis: the backend's GET /users/me is an httpx MockTransport and Redis a dict. Cache entries are
written with an explicit age instead of patching the clock.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import time

import httpx
import pytest

from agentic.core import features
from agentic.core.auth import Caller
from agentic.core.config import settings

USER_ID = "11111111-2222-3333-4444-555555555555"
OTHER_ID = "66666666-7777-8888-9999-000000000000"
CALLER = Caller(user_id=USER_ID, access_token="tok",
                app_headers={"X-App-Platform": "android", "X-App-Build": "120"})
KEY = f"chat:flags:{USER_ID}"
FLAG = "assistant_chat"


class FakeRedis:
    def __init__(self, *, down: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.down = down

    async def get(self, key: str) -> str | None:
        if self.down:
            raise ConnectionError("redis down")
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        if self.down:
            raise ConnectionError("redis down")
        self.data[key] = value
        self.ttl[key] = ex


def me(flags: dict | None) -> httpx.Response:
    """A users/me answer; `flags=None` is the backend leaving `features` out (it couldn't evaluate them)."""
    body: dict = {"personaId": "p1", "firstName": "Ravi"}
    if flags is not None:
        body["features"] = flags
    return httpx.Response(200, json=body)


class Backend:
    """GET /users/me: answers with `reply`, a Response or an exception to raise."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: httpx.Response | Exception = me({FLAG: True})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def redis_fake(monkeypatch) -> FakeRedis:
    fake = FakeRedis()
    monkeypatch.setattr(features, "_pool", fake)
    return fake


@pytest.fixture
async def backend(monkeypatch):
    fake = Backend()
    async with httpx.AsyncClient(base_url="http://backend/api/v1",
                                 transport=httpx.MockTransport(fake.handler)) as client:
        monkeypatch.setattr(features, "_client", client)
        # Explicit windows, so a properties edit doesn't change what these tests mean.
        monkeypatch.setattr(features, "settings",
                            dataclasses.replace(settings, features_cache_seconds=60, features_stale_seconds=600))
        yield fake


def cache(redis_fake: FakeRedis, flags: dict, seconds_ago: float, user_id: str = USER_ID) -> None:
    redis_fake.data[f"chat:flags:{user_id}"] = json.dumps({"features": flags, "at": time.time() - seconds_ago})


# Every way the backend can fail to answer. Factories: a Response object is not reused across tests.
FAILURES = [
    pytest.param(lambda: httpx.Response(503), id="503"),
    pytest.param(lambda: httpx.Response(500), id="500"),
    pytest.param(lambda: httpx.Response(401), id="401"),
    pytest.param(lambda: httpx.ConnectError("refused"), id="connect-error"),
    pytest.param(lambda: httpx.ReadTimeout("slow"), id="read-timeout"),
    pytest.param(lambda: me(None), id="features-left-out"),
    pytest.param(lambda: httpx.Response(200, text="<html>bad gateway</html>"), id="not-json"),
]


async def test_a_fresh_answer_is_used_without_asking_the_backend(backend, redis_fake):
    cache(redis_fake, {FLAG: True}, seconds_ago=10)
    assert await features.is_enabled(CALLER, FLAG) is True
    assert backend.requests == []


async def test_a_miss_asks_users_me_as_the_caller_and_caches_the_whole_map(backend, redis_fake):
    backend.reply = me({FLAG: True, "receipt_ads": False})

    assert await features.is_enabled(CALLER, FLAG) is True

    [request] = backend.requests
    assert request.method == "GET" and request.url.path == "/api/v1/users/me"
    # The backend evaluates for this customer, platform and build: the caller's own identity, as on every call.
    assert request.headers["Authorization"] == "Bearer tok"
    assert request.headers["X-Active-Persona"] == "CUSTOMER"
    assert request.headers["X-App-Platform"] == "android" and request.headers["X-App-Build"] == "120"
    entry = json.loads(redis_fake.data[KEY])
    assert entry["features"] == {FLAG: True, "receipt_ads": False}
    assert abs(entry["at"] - time.time()) < 5
    assert redis_fake.ttl[KEY] == 600  # kept for the stale window, not only the fresh one


async def test_one_read_answers_every_flag(backend, redis_fake):
    backend.reply = me({FLAG: True, "receipt_ads": False})
    await features.is_enabled(CALLER, FLAG)
    assert await features.is_enabled(CALLER, "receipt_ads") is False
    assert len(backend.requests) == 1


@pytest.mark.parametrize("flags", [{FLAG: False}, {}, {FLAG: "true"}, {FLAG: 1}, {FLAG: None}],
                         ids=["off", "missing", "string", "int", "null"])
async def test_off_missing_or_not_a_boolean_reads_as_off(backend, redis_fake, flags):
    # A flag missing from the map was archived or never created: off, like the backend's code default.
    backend.reply = me(flags)
    assert await features.is_enabled(CALLER, FLAG) is False


async def test_an_old_answer_is_read_again(backend, redis_fake):
    cache(redis_fake, {FLAG: True}, seconds_ago=120)
    backend.reply = me({FLAG: False})  # the admin turned it off a minute ago

    assert await features.is_enabled(CALLER, FLAG) is False
    assert len(backend.requests) == 1
    assert json.loads(redis_fake.data[KEY])["features"] == {FLAG: False}


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_backend_failure_serves_the_last_answer_within_the_stale_window(backend, redis_fake, failure):
    cache(redis_fake, {FLAG: True}, seconds_ago=300)
    before = redis_fake.data[KEY]
    backend.reply = failure()

    assert await features.is_enabled(CALLER, FLAG) is True
    assert len(backend.requests) == 1  # it did ask
    assert redis_fake.data[KEY] == before  # and a failure never overwrites the last answer


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_backend_failure_with_nothing_recent_is_unknown(backend, redis_fake, failure):
    cache(redis_fake, {FLAG: True}, seconds_ago=700)  # older than the stale window
    backend.reply = failure()
    assert await features.is_enabled(CALLER, FLAG) is None


async def test_no_answer_at_all_is_unknown_not_off(backend, redis_fake):
    backend.reply = httpx.Response(503)
    assert await features.is_enabled(CALLER, FLAG) is None
    assert redis_fake.data == {}


async def test_redis_down_asks_the_backend_every_time(backend, monkeypatch):
    monkeypatch.setattr(features, "_pool", FakeRedis(down=True))
    assert await features.is_enabled(CALLER, FLAG) is True
    assert await features.is_enabled(CALLER, FLAG) is True
    assert len(backend.requests) == 2


async def test_redis_down_and_the_backend_down_is_unknown(backend, monkeypatch):
    monkeypatch.setattr(features, "_pool", FakeRedis(down=True))
    backend.reply = httpx.Response(503)
    assert await features.is_enabled(CALLER, FLAG) is None


async def test_no_redis_configured_asks_the_backend(backend, monkeypatch):
    monkeypatch.setattr(features, "_pool", None)
    assert await features.is_enabled(CALLER, FLAG) is True
    assert len(backend.requests) == 1


async def test_answers_are_cached_per_user(backend, redis_fake):
    cache(redis_fake, {FLAG: True}, seconds_ago=10, user_id=OTHER_ID)
    backend.reply = me({FLAG: False})
    assert await features.is_enabled(CALLER, FLAG) is False  # never another user's answer
    assert len(backend.requests) == 1


@pytest.mark.parametrize("raw", ["not json{", json.dumps(["x"]), json.dumps({"features": [], "at": 1}),
                                 json.dumps({"features": {FLAG: True}}), json.dumps({"features": {}, "at": "x"})],
                         ids=["not-json", "list", "features-not-a-map", "no-at", "bad-at"])
async def test_an_unreadable_cache_entry_is_a_miss(backend, redis_fake, raw):
    redis_fake.data[KEY] = raw
    backend.reply = me({FLAG: False})
    assert await features.is_enabled(CALLER, FLAG) is False
    assert len(backend.requests) == 1


async def test_a_data_envelope_is_unwrapped(backend, redis_fake):
    backend.reply = httpx.Response(200, json={"data": {"features": {FLAG: True}}})
    assert await features.is_enabled(CALLER, FLAG) is True


async def test_a_failure_logs_the_exception_type_never_its_text(backend, redis_fake, caplog):
    backend.reply = httpx.ConnectError("boom http://backend/api/v1/users/me Bearer tok")
    with caplog.at_level(logging.WARNING, logger=features.logger.name):
        await features.is_enabled(CALLER, FLAG)
    assert "ConnectError" in caplog.text
    assert "boom" not in caplog.text and "tok" not in caplog.text
