"""Naming guard: the assistant's old codename must not creep back into code, prompts or config.

The persona name is a setting (`settings.persona_name`) and may change again, so no persona name
belongs in identifiers, comments or log lines. This scans the shipped tree for the old codename as a
whole word (case-insensitive) and lists every hit as file:line.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Directories and files scanned (relative to the repo root).
SCAN_PATHS = ("src/agentic", "prompts", "tests", "scripts", "config", "Dockerfile-Dev", "Dockerfile-Prod")

# Lines containing one of these are allowed. Empty since the infra names were renamed too (2026-11-03);
# add an entry only for a real external name that can't change.
ALLOWED_INFRA_NAMES: tuple[str, ...] = ()

_OLD_NAME = re.compile(r"\bsia\b", re.IGNORECASE)
_SELF = Path(__file__).resolve()  # this guard names the codename itself, so it skips its own file


def _files() -> list[Path]:
    out: list[Path] = []
    for rel in SCAN_PATHS:
        p = ROOT / rel
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out.extend(f for f in p.rglob("*") if f.is_file() and "__pycache__" not in f.parts)
    return sorted(f for f in out if f.resolve() != _SELF)


def _read_text(path: Path) -> str | None:
    data = path.read_bytes()
    if b"\0" in data:
        return None  # binary
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def test_old_codename_not_used():
    hits: list[str] = []
    for path in _files():
        text = _read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _OLD_NAME.search(line) and not any(name in line for name in ALLOWED_INFRA_NAMES):
                hits.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}: {line.strip()}")
    assert not hits, "old codename found (use 'the assistant' or settings.persona_name):\n" + "\n".join(hits)
