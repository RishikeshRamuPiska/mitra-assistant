"""
Where a finished run is shared (MODEL_BENCHMARK_PLAN.md §10): a message to Slack.

    Slack  with evals.slack-webhook-url set (EVALS_SLACK_WEBHOOK_URL): one message with each model's headline
           numbers and where the run is in Langfuse.

The run's files stay in evals/runs/<run_id>/ (evals/record.py); a CI run keeps them as a workflow artifact.
"""
from __future__ import annotations

import httpx


def _pct(value: float | None) -> str:
    return "–" if value is None else f"{100 * value:.1f}%"


def message(run: dict, summaries: dict[str, dict], langfuse: str | None) -> str:
    """The Slack message (mrkdwn): what ran, each model's numbers, where to look."""
    git = run["git"]
    lines = [f"*Mitra evals finished:* {run['suite']} · {len(summaries)} model(s) × {run['repeat']} · "
             f"{run['catalogue']['source']} catalogue · `{git['branch']}` @ `{git['commit'][:7]}`"]
    for model, s in sorted(summaries.items(), key=lambda kv: -(kv[1]["pass_at_1"] or 0)):
        role = {"recommended": " (recommended)", "production": " (production)"}.get(s.get("role", ""), "")
        cost = f"₹{s['cost_inr']:.2f}/conv" if s.get("cost_inr") is not None else "cost –"
        judged = f", judge {_pct(s['judge_pass'])}" if s.get("judged") else ""
        lines.append(f"• *{model}*{role}: passed {_pct(s['pass_at_1'])} ({_pct(s['pass_ci_low'])}–"
                     f"{_pct(s['pass_ci_high'])}), success {_pct(s['success'])}{judged}, {cost}")
    if langfuse:
        lines.append(f"Langfuse: {langfuse}")
    return "\n".join(lines)


def notify(webhook: str, text: str, client: httpx.Client | None = None) -> None:
    """Posts to a Slack incoming webhook. Raises on an HTTP error: the caller reports it, the run is unaffected."""
    if client is None:
        httpx.post(webhook, json={"text": text}, timeout=10).raise_for_status()
    else:
        client.post(webhook, json={"text": text}).raise_for_status()
