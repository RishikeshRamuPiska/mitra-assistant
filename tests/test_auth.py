"""core.auth — customer token verification (docs/MOBILE_AGENT_DESIGN.md §3). No network.

Tokens are signed here with a throwaway EC P-256 key (ES256, like Supabase) and the JWKS lookup is
monkeypatched to return its public half, so the real jwt.decode path (alg, issuer, expiry, required
claims) is what's under test — only the key fetch is faked.
"""
from __future__ import annotations

import dataclasses
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from agentic.core import auth
from agentic.core.auth import AuthError, authenticate

ISSUER = "https://test-project.supabase.co/auth/v1"
USER_ID = "11111111-2222-3333-4444-555555555555"
_KEY = ec.generate_private_key(ec.SECP256R1())


@pytest.fixture(autouse=True)
def _fake_jwks(monkeypatch):
    """Pin settings to known values and serve our public key for any kid."""
    test_settings = dataclasses.replace(
        auth.settings, auth_mode="supabase", supabase_issuer_uri=ISSUER, allowed_platforms=("ios", "android")
    )
    monkeypatch.setattr(auth, "settings", test_settings)
    monkeypatch.setattr(
        auth._jwks_client, "get_signing_key_from_jwt", lambda token: SimpleNamespace(key=_KEY.public_key())
    )


def _token(*, sub: str = USER_ID, iss: str = ISSUER, exp_in: int = 3600, key=_KEY, **extra) -> str:
    now = int(time.time())
    claims = {"sub": sub, "iss": iss, "iat": now, "exp": now + exp_in, "aud": "authenticated", **extra}
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "test-kid"})


def _headers(token: str | None = None, platform: str | None = "android", **extra) -> dict[str, str]:
    h = dict(extra)
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    if platform is not None:
        h["X-App-Platform"] = platform
    return h


async def test_valid_token_returns_caller_with_forwarded_headers():
    token = _token()
    caller = await authenticate(
        _headers(token, **{"X-App-Version": "1.4.0", "X-Installation-Id": "inst-1", "X-Unrelated": "drop-me"})
    )

    assert caller.user_id == USER_ID
    assert caller.access_token == token
    assert caller.app_headers == {"X-App-Platform": "android", "X-App-Version": "1.4.0", "X-Installation-Id": "inst-1"}
    backend = caller.backend_headers()
    assert backend["Authorization"] == f"Bearer {token}"
    assert backend["X-Active-Persona"] == "CUSTOMER"
    assert backend["X-App-Version"] == "1.4.0"
    assert "X-Unrelated" not in backend


async def test_token_is_not_in_repr():
    caller = await authenticate(_headers(_token()))
    assert caller.access_token not in repr(caller)


async def test_missing_token_is_login_required():
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(None))
    assert (e.value.status, e.value.code) == (401, "login_required")


async def test_non_bearer_authorization_is_login_required():
    with pytest.raises(AuthError) as e:
        await authenticate({"Authorization": "Basic abc", "X-App-Platform": "ios"})
    assert (e.value.status, e.value.code) == (401, "login_required")


async def test_expired_token():
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(exp_in=-3600)))  # well past the 30s leeway
    assert (e.value.status, e.value.code) == (401, "token_expired")


async def test_wrong_issuer_is_invalid_token():
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(iss="https://other-project.supabase.co/auth/v1")))
    assert (e.value.status, e.value.code) == (401, "invalid_token")


async def test_wrong_signing_key_is_invalid_token():
    other_key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(key=other_key)))
    assert (e.value.status, e.value.code) == (401, "invalid_token")


async def test_garbage_token_is_invalid_token(monkeypatch):
    # The real PyJWKClient raises on an undecodable token before any fetch; mimic that.
    def _raise(token):
        raise jwt.DecodeError("not a jwt")

    monkeypatch.setattr(auth._jwks_client, "get_signing_key_from_jwt", _raise)
    with pytest.raises(AuthError) as e:
        await authenticate(_headers("not-a-jwt"))
    assert (e.value.status, e.value.code) == (401, "invalid_token")


@pytest.mark.parametrize("platform", ["web", "", None])
async def test_bad_or_missing_platform_is_app_only(platform):
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(), platform=platform))
    assert (e.value.status, e.value.code) == (403, "app_only")


async def test_user_facing_messages_follow_persona_name(monkeypatch):
    # The persona name is config (persona.name), read at call time — never baked into the message.
    monkeypatch.setattr(auth, "settings", dataclasses.replace(auth.settings, persona_name="Tara"))
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(), platform="web"))
    assert e.value.message == "Tara is available in the Communitie app."
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(None))
    assert e.value.message == "Please sign in to chat with Tara."


async def test_header_lookup_is_case_insensitive():
    token = _token()
    caller = await authenticate({"authorization": f"bearer {token}", "x-app-platform": "IOS", "x-app-build": "42"})
    assert caller.user_id == USER_ID
    assert caller.app_headers["X-App-Build"] == "42"


async def test_access_token_key_form_for_voice_request_data():
    # The voice offer's requestData carries the token as a bare key, not an Authorization header.
    token = _token()
    caller = await authenticate({"access_token": token, "X-App-Platform": "android", "session_id": "s"})
    assert caller.user_id == USER_ID
    assert caller.access_token == token


async def test_non_string_values_in_request_data_fail_cleanly():
    # requestData is arbitrary client JSON — a non-string must be a clean AuthError, not a 500.
    with pytest.raises(AuthError) as e:
        await authenticate({"access_token": _token(), "X-App-Platform": 1})
    assert e.value.code == "app_only"
    with pytest.raises(AuthError) as e:
        await authenticate({"access_token": {"nested": True}, "X-App-Platform": "ios"})
    assert e.value.code == "login_required"


async def test_token_close_to_expiry_is_refused_so_the_app_refreshes_first():
    # Valid for 60s, under the 120s floor: refused with the same code as a real expiry, so the app's
    # one refresh-and-replay path handles both before any turn runs on a dying token.
    with pytest.raises(AuthError) as e:
        await authenticate(_headers(_token(exp_in=60)))
    assert (e.value.status, e.value.code) == (401, "token_expired")

    caller = await authenticate(_headers(_token(exp_in=600)))
    assert 590 < caller.seconds_left() <= 600
