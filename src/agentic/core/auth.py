"""
Customer authentication — the agent is available ONLY to signed-in users of the mobile app.

The app sends the same headers it sends the backend (communitie-app lib/api-headers.ts):
  Authorization: Bearer <Supabase access token>
  X-Installation-Id, X-App-Platform (android|ios), X-App-Version, X-App-Build, X-App-Runtime,
  X-App-Update-Id

We verify the token exactly like the backend's SupabaseJwtConfig (JWKS, ES256, issuer + expiry,
no audience check), then FORWARD it on every backend call — the backend re-verifies and resolves
the customer, so carts/payments/bookings are owner-gated by the backend, not by us. Verifying here
too keeps anonymous traffic off the LLM (cost) and gives the rate limiter a real identity.

X-App-Platform is a soft gate (a header anyone can set). The JWT is the real one. Hardening to
App Attest / Play Integrity is tracked in docs/MOBILE_AGENT_DESIGN.md.

Token expiry is invisible to the user (design §3.1). A token that is expired OR close to it
(auth.min-token-remaining-seconds) gets 401 token_expired before anything runs; the app refreshes
it and replays the same request. On voice the app pushes refreshed tokens into the live call.

The access token lives only in the request-scoped Caller — never in the Redis session, never in
a tool schema, never in a log line.

Demo mode (auth.mode=demo) is for the demo page against the in-process demo backend (agentic/demo): no sign-in,
and each browser is its own user, named by the X-Installation-Id it keeps in local storage. When
demo.access-code is set, the page must send it as X-Demo-Code. The rate limiter's shared demo window
(core/session/ratelimit.py) caps the spend, since anyone can mint a new browser id.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

import jwt
from jwt import PyJWKClient

from agentic.core.config import settings
from agentic.core.error_codes import ApiErrorCode

logger = logging.getLogger(__name__)

# Forwarded verbatim to the backend (AppClientHeaders.java). X-App-Platform also matters for
# business rules there — global coupons are refused for web (COUPON_APP_ONLY 400.154).
FORWARDED_APP_HEADERS = (
    "X-Installation-Id",
    "X-App-Platform",
    "X-App-Version",
    "X-App-Build",
    "X-App-Runtime",
    "X-App-Update-Id",
)
_PERSONA_HEADER = "X-Active-Persona"
_CUSTOMER_PERSONA = "CUSTOMER"
_LEEWAY_SECONDS = 30  # small clock skew allowance; the backend re-verifies with its own clock
_DEMO_CODE_HEADER = "X-Demo-Code"
_DEMO_TOKEN = "demo"  # what the demo backend gets as a token: it checks none
_DEMO_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# Never fetched in demo mode (no Supabase): the client is built either way, and fetches keys only on first use.
_UNUSED_JWKS_URI = "https://supabase.invalid/auth/v1/.well-known/jwks.json"

# Keys cached in-process; PyJWKClient refetches on an unknown kid (Supabase key rotation).
_jwks_client = PyJWKClient(settings.supabase_jwks_uri or _UNUSED_JWKS_URI, cache_keys=True, lifespan=3600)


class AuthError(Exception):
    """Rejected caller. `status` is the HTTP status the API layer should return."""

    def __init__(self, status: int, code: ApiErrorCode, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Caller:
    """The verified signed-in customer for ONE request / voice call. Never persisted."""

    user_id: str  # Supabase auth user id (JWT `sub`) — session owner + rate-limit key
    access_token: str = field(repr=False)
    app_headers: Mapping[str, str] = field(default_factory=dict)
    expires_at: int | None = None  # JWT `exp` (epoch seconds)

    def seconds_left(self) -> float:
        return float("inf") if self.expires_at is None else self.expires_at - time.time()

    def backend_headers(self) -> dict[str, str]:
        """Headers for every backend call: the caller's own token, CUSTOMER persona, app headers."""
        return {
            **self.app_headers,
            "Authorization": f"Bearer {self.access_token}",
            _PERSONA_HEADER: _CUSTOMER_PERSONA,  # required on /customers/me/** (JwtAuthenticationFilter)
        }


def _header(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive lookup that works for Starlette Headers and plain dicts alike.

    Non-string values read as absent: the voice requestData is arbitrary client JSON, and a number or
    object there must fail auth cleanly, not raise AttributeError (a 500).
    """
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == lowered), None)
    return value.strip() if isinstance(value, str) else ""


def _decode(token: str) -> dict:
    """Blocking (JWKS fetch on a cache miss) — call via asyncio.to_thread."""
    signing_key = _jwks_client.get_signing_key_from_jwt(token)
    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["ES256"],
        issuer=settings.supabase_issuer_uri,
        leeway=_LEEWAY_SECONDS,
        options={"require": ["exp", "sub", "iss"], "verify_aud": False},  # parity: backend skips aud
    )


async def authenticate(headers: Mapping[str, str]) -> Caller:
    """Verify a mobile-app caller from request headers (or the voice offer's requestData).

    Accepts either an `Authorization: Bearer <t>` header or a bare `access_token` key (the voice
    client puts headers inside requestData). Raises AuthError on any failure.
    """
    if settings.auth_mode == "demo":
        return _demo_caller(headers)

    platform = _header(headers, "X-App-Platform").lower()
    if settings.allowed_platforms and platform not in settings.allowed_platforms:
        raise AuthError(403, ApiErrorCode.APP_ONLY, f"{settings.persona_name} is available in the Communitie app.")

    auth = _header(headers, "Authorization")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else _header(headers, "access_token")
    if not token:
        raise AuthError(401, ApiErrorCode.LOGIN_REQUIRED, f"Please sign in to chat with {settings.persona_name}.")

    try:
        claims = await asyncio.to_thread(_decode, token)
    except jwt.ExpiredSignatureError as e:
        raise AuthError(401, ApiErrorCode.TOKEN_EXPIRED, "Your session expired. Please try again.") from e
    except (jwt.PyJWTError, jwt.PyJWKClientError) as e:
        logger.warning("rejected access token (%s)", type(e).__name__)
        raise AuthError(401, ApiErrorCode.INVALID_TOKEN, "Please sign in again.") from e

    # Expired-but-within-leeway and about-to-expire tokens are both refused: a turn runs for up to a
    # minute of backend calls on this token, so it must outlive the turn. Same code as a plain expiry,
    # so the app's one refresh-and-replay path covers both.
    if claims["exp"] - time.time() < settings.auth_min_token_remaining_seconds:
        raise AuthError(401, ApiErrorCode.TOKEN_EXPIRED, "Your session expired. Please try again.")

    app_headers = {name: v for name in FORWARDED_APP_HEADERS if (v := _header(headers, name))}
    return Caller(user_id=str(claims["sub"]), access_token=token, app_headers=app_headers,
                  expires_at=int(claims["exp"]))


def _demo_caller(headers: Mapping[str, str]) -> Caller:
    """A demo-page visitor: the access code if one is set, then the browser's own id as the user."""
    code = settings.demo_access_code
    if code and not hmac.compare_digest(_header(headers, _DEMO_CODE_HEADER).encode(), code.encode()):
        raise AuthError(401, ApiErrorCode.LOGIN_REQUIRED,
                        f"Enter the demo access code to chat with {settings.persona_name}.")
    installation = _header(headers, "X-Installation-Id")
    browser = installation if _DEMO_ID.match(installation) else "anonymous"
    app_headers = {name: v for name in FORWARDED_APP_HEADERS if (v := _header(headers, name))}
    app_headers["X-Installation-Id"] = browser  # the demo backend keeps each browser's cart and bookings apart
    return Caller(user_id=f"demo-{browser}", access_token=_DEMO_TOKEN, app_headers=app_headers)
