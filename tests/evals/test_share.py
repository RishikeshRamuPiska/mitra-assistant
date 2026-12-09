"""A finished run shared (plan §10): a Slack message."""
import json

import httpx

from evals import share


def _summary(passed: float, role: str, cost: float) -> dict:
    return {"pass_at_1": passed, "pass_ci_low": passed - .03, "pass_ci_high": passed + .02, "success": passed + .01,
            "cost_inr": cost, "role": role}


def test_the_slack_message_names_each_model_and_where_to_look() -> None:
    run = {"suite": "scenarios", "repeat": 3, "catalogue": {"source": "dummy"},
           "git": {"branch": "feat/evals-tau-tasks", "commit": "7605fbd0123"}}
    text = share.message(run, {"sarvam-105b": _summary(.835, "production", .22),
                               "deepseekv4.1-flash-1017": _summary(.96, "recommended", .13)},
                         "https://cloud.langfuse.com, ...")
    lines = text.splitlines()
    assert lines[0] == ("*Mitra evals finished:* scenarios · 2 model(s) × 3 · dummy catalogue · "
                        "`feat/evals-tau-tasks` @ `7605fbd`")
    assert lines[1].startswith("• *deepseekv4.1-flash-1017* (recommended): passed 96.0% (93.0%–98.0%)")
    assert "*sarvam-105b* (production)" in lines[2] and "₹0.22/conv" in lines[2]
    assert "Langfuse: https://cloud.langfuse.com" in text


def test_slack_gets_a_text_message() -> None:
    posted = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: posted.append(json.loads(r.content)) or httpx.Response(200)))
    share.notify("https://hooks.slack.example/T/B/x", "hello", client=client)
    assert posted == [{"text": "hello"}]
