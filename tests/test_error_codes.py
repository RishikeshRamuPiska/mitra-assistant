"""core.error_codes: every error_code the service sends is declared there, and used from there.

Pinned: each code the customer prompt tells the model about exists (rename a code and the prompt
must change with it); no error call site passes a raw string; the app-facing codes only grow.
"""
from __future__ import annotations

import re

from agentic.core import PROJECT_ROOT
from agentic.core.error_codes import ApiErrorCode, ToolErrorCode

SRC = PROJECT_ROOT / "src" / "agentic"
_CALL_WITH_LITERAL = re.compile(r'(?:tool_error|_error)\(\s*"|(?:error_response|AuthError)\(\d+,\s*"|"code": "')


def test_every_code_the_prompt_names_is_a_tool_error_code():
    prompt = (PROJECT_ROOT / "prompts" / "roles" / "customer.md").read_text(encoding="utf-8")
    section = prompt.split("# When a tool says no", 1)[1].split("\n# ", 1)[0]
    named = set(re.findall(r"`([a-z_]+)`", section)) - {"error_code", "backend_code"}
    assert named, "the prompt's error section moved; update this test"
    assert named <= {c.value for c in ToolErrorCode}, named - {c.value for c in ToolErrorCode}


def test_error_call_sites_use_the_enums_not_strings():
    offenders = [f"{path.relative_to(SRC)}:{n}" for path in SRC.rglob("*.py")
                 for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if _CALL_WITH_LITERAL.search(line)]
    assert offenders == []


def test_app_facing_codes_only_grow():
    shipped = {"login_required", "token_expired", "invalid_token", "app_only", "rate_limited",
               "invalid_session_id", "service_unavailable", "voice_disabled", "invalid_offer",
               "call_not_found", "turn_failed", "assistant_disabled"}
    assert shipped <= {c.value for c in ApiErrorCode}
    assert ApiErrorCode.TURN_FAILED == "turn_failed"  # a StrEnum is the string on the wire
