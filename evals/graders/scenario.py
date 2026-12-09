"""Rules for a whole conversation: the cards, tools, tool arguments and words a scenario expects or forbids."""
from __future__ import annotations

import re

from evals.datasets.scenarios import Scenario

# Words only one of the two languages uses, when written in English letters. Shared ones ("ki", "lo",
# "chala", "sare") tell nothing apart, so they're in neither. Telugu is mostly its verb endings ("ayyayi",
# "teesukellala", "chesanu"): across the 2026-11-15 benchmark's 2,787 English and Hindi replies, none matched.
_HINDI = (r"\b(hai|hain|kya|aur|mein|nahi|nahin|aap|karo|kar|karna|kariye|wala|wale|wali|gaya|gayi|raha|rahi|"
          r"hoga|liye|abhi)\b")
_TELUGU = (r"\b(\w*t?h?undi|\w*ayyindi|\w*ayindi|\w*ayyayi|\w*ayyai|\w+[ao]chu|\w+taru|\w+(?:s|t|th|tt)anu|"
           r"\w+(?:pp|kk|y|yy|d|ch)andi|\w+ondi|\w+llala|\w+llana|\w+mantara|\w+lante|\w+unte|\w+pote|\w{4,}tho|"
           r"unnayi|unnai|undadu|chey|cheyyi|chesi|chusi|cheppu|vellu|kalisi|kotha|roju|raatri|meeku|meeru|mee|nenu|"
           r"naaku|kosam|ledu|kaadu|vaddu|avunu|bagundi|baagundi|akkada|ikkada|emi|enti|ippudu|tarvata|taruvata|"
           r"ayyaka|nunchi|nundi|varaku|okati|rendu|oka|idi|adi|ani|ane|kani|kuda|mariyu|"
           # The casual "you" and "look" Mitra uses with its young users (identity.md, 2026-11-23): none of the
           # 2026-11-23 benchmark's 4,420 English and Hindi replies has one.
           r"nuvvu|nuvu|neeku|nee|ninnu|neetho|chudu|choodu)\b")
# Most users are young, so Telugu is casual (identity.md, 2026-11-23). Off tone: the polite forms ("meeru",
# "meeku", "mee", "garu", "andi" on its own as in "best andi", and the "-andi" of "chudandi"), and slang
# names for the user copied back ("mowa", "bava"). Three letters before "-andi", so "bandi" isn't one. "ra" is
# left to the prompt: it's also the verb "come" ("book theesukuni ra", 2026-11-23 eval).
# "ibbandi" (trouble) ends in -andi but isn't a respect form (26 Nov: "beginner aina ibbandi ledu").
TELUGU_OFF_TONE = r"\b(andi|garu|meeru|meeku|mee|mowa|bava|babai|bro)\b|\b(?!ibbandi\b)\w{3,}andi\b"
# What a reply in each language holds, and what it never does (matched ignoring case).
LANGUAGES = {
    "Hinglish": (_HINDI, _TELUGU),
    "Telugu in English letters": (_TELUGU, _HINDI),
    "Hindi": (r"[ऀ-ॿ]", r"[ఀ-౿]"),
    "Telugu": (r"[ఀ-౿]", r"[ऀ-ॿ]"),
}


def fill(pattern: str | None, picks: dict[str, str] | None) -> str | None:
    """A rule's `{pick}` placeholders replaced by that pick, escaped, so a rule can name the catalogue's own
    words (a slot id, the day a trip ends). Regex braces (`{4,}`, `{2}`) aren't pick names and stay."""
    if not pattern or not picks:
        return pattern
    return re.sub(r"\{(\w+)\}", lambda m: re.escape(picks[m[1]]) if m[1] in picks else m[0], pattern)


def check_scenario(s: Scenario, log: list[dict], picks: dict[str, str] | None = None) -> list[str]:
    log = [t for t in log if t["graded"]]  # warm-up turns set the scene; the rules judge what follows
    cards = {c for t in log for c in t["cards"]}
    tools = {x for t in log for x in t["tools"]}
    calls = " ".join(c for t in log for c in t["calls"])
    last = log[-1]["reply"]
    expect, forbid = fill(s.expect, picks), fill(s.forbid, picks)
    expect_call, forbid_call = fill(s.expect_call, picks), fill(s.forbid_call, picks)
    fails = []
    if s.expect_card and s.expect_card not in cards:
        fails.append(f"NO-CARD:{s.expect_card}")
    if s.forbid_card and s.forbid_card in cards:
        fails.append(f"BAD-CARD:{s.forbid_card}")
    if s.expect_tool and s.expect_tool not in tools:
        fails.append(f"NO-TOOL:{s.expect_tool}")
    if s.forbid_tool and s.forbid_tool in tools:
        fails.append(f"BAD-TOOL:{s.forbid_tool}")
    if expect_call and not re.search(expect_call, calls):
        fails.append("CALL-MISSING-EXPECTED")
    if forbid_call and re.search(forbid_call, calls):
        fails.append("CALL-HAS-FORBIDDEN")
    if expect and not re.search(expect, last):
        fails.append("REPLY-MISSING-EXPECTED")
    if forbid and re.search(forbid, " ".join(t["reply"] for t in log)):
        fails.append("REPLY-HAS-FORBIDDEN")
    if s.language:
        must, must_not = LANGUAGES[s.language]
        fails += [f"WRONG-LANGUAGE:{n}" for n, t in enumerate(log, 1)
                  if not re.search(must, t["reply"], re.I) or re.search(must_not, t["reply"], re.I)]
    if s.language == "Telugu in English letters":
        fails += [f"TELUGU-TONE:{n}" for n, t in enumerate(log, 1) if re.search(TELUGU_OFF_TONE, t["reply"], re.I)]
    return fails
