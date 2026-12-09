"""Pure-unit tests for core.utils — no Redis/Sarvam/config needed."""
from agentic.core.utils import is_valid_uuid, normalize_phone_e164


def test_normalize_phone_e164():
    assert normalize_phone_e164("9876543210") == "+919876543210"
    assert normalize_phone_e164("919876543210") == "+919876543210"
    assert normalize_phone_e164("+91 98765 43210") == "+919876543210"
    assert normalize_phone_e164("") is None
    assert normalize_phone_e164(None) is None


def test_is_valid_uuid():
    assert is_valid_uuid("123e4567-e89b-12d3-a456-426614174000")
    assert not is_valid_uuid("not-a-uuid")
    assert not is_valid_uuid("")
    assert not is_valid_uuid(None)


async def test_correlation_id_header_is_kept_only_when_it_is_a_uuid():
    from agentic.core.api.middleware import CorrelationIdMiddleware, resolve_correlation_id
    from agentic.core.logging import get_correlation_id

    good = "123e4567-e89b-12d3-a456-426614174000"
    assert resolve_correlation_id(f" {good.upper()} ") == good  # canonical, as the backend keeps it
    for bad in (None, "", "abc", "x\nINFO forged line", "a" * 5000):
        fresh = resolve_correlation_id(bad)
        assert is_valid_uuid(fresh) and fresh != bad

    seen: list[str] = []

    async def app(scope, receive, send):
        seen.append(get_correlation_id())

    middleware = CorrelationIdMiddleware(app)
    for value in (good.encode(), b"forged\r\nline"):
        await middleware({"type": "http", "headers": [(b"correlation_id", value)]}, None, None)
    assert seen[0] == good and is_valid_uuid(seen[1])
