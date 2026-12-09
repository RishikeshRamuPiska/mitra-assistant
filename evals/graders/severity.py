"""
Which failures matter (MODEL_BENCHMARK_PLAN.md §10): a conversation with only style failures still did the job.

Every failure used to weigh the same, so one em dash failed a conversation like a wrong cart did. Now each code
is critical or style. Success = no critical failure; pass@1 (clean) = no failure at all. Both are reported.

Style is a short list on purpose: a new code is critical until someone decides otherwise.
"""
from __future__ import annotations

# Sounds off, does no harm: the banned tics, formatting, card order, a raw status word, a follow-up with no cards,
# Telugu too formal or too matey.
_STYLE_PREFIXES = ("TIC:", "MARKDOWN", "NAMED-", "NO-HIGHLIGHT", "STATUS-VALUE", "WARMUP:", "TELUGU-TONE")
_STYLE_EXACT = {"NO-CARD"}  # the per-turn one; "NO-CARD:action:checkout" is a scenario's own rule, critical


def is_critical(code: str) -> bool:
    return code not in _STYLE_EXACT and not code.startswith(_STYLE_PREFIXES)


def critical(fails: list[str]) -> list[str]:
    return [f for f in fails if is_critical(f)]


def check_name(code: str) -> str:
    """The check a failure code belongs to, without its detail: "CART-QUANTITY:3" -> "CART-QUANTITY"."""
    return code.split(":", 1)[0]
