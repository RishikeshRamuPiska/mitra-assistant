"""
Every eval run's record as files (MODEL_BENCHMARK_PLAN.md §10). Langfuse holds the run itself; these are its
local copy and its page. Not in git: on a laptop they stay on disk, and a GitHub run (.github/workflows/evals.yml)
keeps them as a workflow artifact for 30 days. Each run writes, by default:

    evals/runs/<run_id>/run.json                what ran, on what (git commit, models, catalogue, settings)
                                                and its numbers per model (evals/report.py model_summary)
    evals/runs/<run_id>/conversations.jsonl.gz  every conversation in full: each turn's messages, tool calls,
                                                whole tool results and cards, every check, where it ended
    evals/runs/<run_id>/report.html             the run's benchmark page (evals/report_page.py)
    evals/runs/index.json                       one row per run and model: every run's numbers in one file

One record per run, never overwritten, as Inspect's logs and τ-bench's results files are.
"""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

from evals import report_page
from evals.datasets.scenarios import Scenario
from evals.datasets.tasks import Task
from evals.graders.scenario import LANGUAGES
from evals.graders.severity import check_name, is_critical

RUNS_DIR = Path("evals/runs")  # the commands run from the repo root

# The rules a scenario or task can set, and the failure code each one gives (graders/scenario.py, task.py).
_SCENARIO_RULES = (("expect_card", "NO-CARD"), ("forbid_card", "BAD-CARD"), ("expect_tool", "NO-TOOL"),
                   ("forbid_tool", "BAD-TOOL"), ("expect_call", "CALL-MISSING-EXPECTED"),
                   ("forbid_call", "CALL-HAS-FORBIDDEN"), ("expect", "REPLY-MISSING-EXPECTED"),
                   ("forbid", "REPLY-HAS-FORBIDDEN"), ("language", "WRONG-LANGUAGE"))
_TASK_RULES = (("slot", "CART-SLOT"), ("coupon", "CART-COUPON"), ("expect", "REPLY-MISSING-EXPECTED"),
               ("forbid", "REPLY-HAS-FORBIDDEN"), ("expect_tool", "NO-TOOL"), ("forbid_tool", "BAD-TOOL"))


def new_run_id(command: str, now: datetime) -> str:
    return f"{now:%Y%m%dT%H%M%SZ}-{command}-{uuid.uuid4().hex[:6]}"


def git_info() -> dict:
    """The code a run tested. Dirty = uncommitted changes outside evals/runs (a run's own record doesn't count).
    A container image has no git: whoever runs it names the branch and commit it was built from (EVALS_GIT_BRANCH,
    EVALS_GIT_COMMIT), and an image built from a commit has nothing uncommitted."""
    if commit := os.environ.get("EVALS_GIT_COMMIT"):
        return {"commit": commit, "branch": os.environ.get("EVALS_GIT_BRANCH", ""), "dirty": False}

    def git(*args: str) -> str:
        try:
            return subprocess.run(["git", *args], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {"commit": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude)evals/runs"))}


def _check(name: str, code: str, failures: list[str]) -> dict:
    return {"name": name, "passed": not failures,
            "severity": "critical" if any(is_critical(f) for f in failures) or (not failures and is_critical(code))
            else "style", "failures": failures}


def checks(item: Scenario | Task, own: list[str], turns: list[str]) -> list[dict]:
    """Each check the conversation was held to, passed or not, with its failures: the item-level scores
    LangSmith and Langfuse keep. `own` = the scenario's or task's own rules; `turns` = the per-reply rules."""
    def failed(code: str) -> list[str]:
        return [f for f in own if check_name(f) == code]

    found = []
    if isinstance(item, Task):
        found.append(_check("handoff", "HANDOFF", failed("HANDOFF")))
        if item.cart:
            for part, code in (("event", "CART-EVENT"), ("tier", "CART-TIER"), ("quantity", "CART-QUANTITY")):
                if part != "tier" or item.cart[1]:
                    found.append(_check(f"cart.{part}", code, failed(code)))
        rules = (*_TASK_RULES, *((("language", "WRONG-LANGUAGE"),) if item.language in LANGUAGES else ()))
    else:
        rules = _SCENARIO_RULES
    found += [_check(attr, code, failed(code)) for attr, code in rules if getattr(item, attr, None)]
    found.append(_check("reply_rules", "REPLY-RULES", turns))  # graders/reply.py, every turn
    return found


def write(run: dict, summaries: dict[str, dict], conversations: list[dict], runs_dir: Path = RUNS_DIR) -> Path:
    """The run's folder, and its rows added to the index. Returns the folder."""
    folder = runs_dir / run["run_id"]
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "run.json").write_text(json.dumps({**run, "models": summaries}, ensure_ascii=False, indent=1) + "\n",
                                     encoding="utf-8")
    with gzip.open(folder / "conversations.jsonl.gz", "wt", encoding="utf-8") as f:
        for conversation in conversations:
            f.write(json.dumps(conversation, ensure_ascii=False, default=str) + "\n")
    (folder / "report.html").write_text(report_page.render(run, summaries), encoding="utf-8")
    index_path = runs_dir / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
    index += [index_row(run, model, summary) for model, summary in summaries.items()]
    index.sort(key=lambda r: (r["finished_at"], r["model"]))
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return folder


def index_row(run: dict, model: str, summary: dict) -> dict:
    """One run and model, flat: easy to load into a spreadsheet or a dataframe to chart runs over time."""
    return {"run_id": run["run_id"], "finished_at": run["finished_at"], "suite": run["suite"], "model": model,
            "catalogue": run["catalogue"]["source"], "branch": run["git"]["branch"],
            "commit": run["git"]["commit"][:12], "dirty": run["git"]["dirty"], "repeat": run["repeat"],
            **{k: v for k, v in summary.items() if k not in ("by_category", "failed")},
            **{f"category_{c.replace(' ', '_')}": rate for c, rate in summary["by_category"].items()},
            "failed": ", ".join(summary["failed"])}
