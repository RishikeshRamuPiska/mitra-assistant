"""The model benchmark's plumbing: spans to call rows, rows to per-model numbers, models and categories."""
import argparse
import json
from types import SimpleNamespace

import pytest

from agentic.agents.assistant import agent
from evals import metrics, models
from evals.__main__ import _models, _plan, _previous
from evals.datasets.scenarios import CATEGORIES, scenarios
from evals.report import model_summary, summarize


def _span(name: str, ms: int = 100, **attrs) -> SimpleNamespace:
    return SimpleNamespace(name=name, attributes=attrs, start_time=0, end_time=ms * 1_000_000)


def test_chat_spans_become_call_rows_and_tool_spans_count_invalid_arguments() -> None:
    spans = [_span("invoke_agent Mitra"),
             _span("chat glm5.3-flash", 900, **{"gen_ai.usage.input_tokens": 10_000,
                                                "gen_ai.usage.cache_read.input_tokens": 8_000,
                                                "gen_ai.usage.output_tokens": 60, "app.cost_inr": 0.05,
                                                "app.ttft_ms": 400}),
             _span("chat glm5.3-flash", 15_000, **{"error.type": "ReadTimeout", "app.retried": True}),
             _span("execute_tool get_event", **{"app.tool.error_code": "invalid_arguments"}),
             _span("execute_tool search_events")]
    rows = metrics.calls(spans)
    assert [r["ms"] for r in rows] == [900, 15_000]
    assert rows[0] == {"input": 10_000, "cached": 8_000, "output": 60, "cost_inr": 0.05, "ttft_ms": 400,
                       "ms": 900, "error": None, "retried": False}
    assert rows[1]["error"] == "ReadTimeout" and rows[1]["retried"] is True
    assert metrics.tool_errors(spans) == (1, 2)


def _row(model: str, scenario: str, passed: bool, category: str = "booking", run: int = 1,
         fails: list[str] | None = None) -> dict:
    call = {"input": 10_000, "cached": 5_000, "output": 50, "cost_inr": 0.1, "ttft_ms": 500, "ms": 1_000,
            "error": None, "retried": False}
    return {"kind": "conversation", "model": model, "run": run, "scenario": scenario, "category": category,
            "passed": passed, "fails": fails or ([] if passed else ["CART-QUANTITY:3"]),
            "replies": ["Pick the trek.", "Want me to book it?"], "words": [3, 5],
            "turn_seconds": [1.0, 2.0], "calls": [call, call], "tools_invalid": 0, "tools_total": 2}


def test_report_gives_pass_at_1_success_pass_all_runs_cost_and_categories() -> None:
    rows = [_row("a", "x", True), _row("a", "x", False, run=2), _row("a", "y", True), _row("a", "y", True, run=2),
            _row("a", "z", False, category="safety", fails=["TIC:—"]),
            _row("a", "z", False, category="safety", run=2, fails=["TIC:—"])]
    out = summarize(rows)
    line = next(line for line in out.splitlines() if line.startswith("| a |"))
    # 3 of 6 passed; z failed on style alone, so 5 of 6 succeeded; only y passed every run; safety is z
    # (never passed); cost is two ₹0.10 calls.
    assert line.startswith("| a | 50% | 19%–81% |")  # 3 of 6, and its 95% range (Wilson)
    assert "| 83% | - | 33% (k=2) | 0% | ₹0.20 | 50% |" in line  # "-": nothing judged
    assert "| 50% | 50% |" in line  # replies ending in "?" and "want me to"
    assert "| booking | safety |" in out and "| a | 75% | 0% |" in out  # booking: x, x, y, y = 3 of 4
    assert "Model (judge)" not in out


def _verdict(failed: tuple[str, ...] = (), na: tuple[str, ...] = (), cost: float = 0.5) -> dict:
    verdicts = {c: {"reason": "r", "verdict": "n/a" if c in na else "fail" if c in failed else "pass"}
                for c in ("answered", "fit", "grounded", "tone", "language")}
    return {"model": "gpt-6.2-sol", "verdicts": verdicts, "passed": not failed, "failed": list(failed),
            "cost_inr": cost, "error": None}


def test_the_judges_numbers_sit_beside_the_rules_and_skip_what_didnt_apply() -> None:
    rows = [{**_row("a", "x", True), "judge": _verdict()},
            {**_row("a", "y", True), "judge": _verdict(failed=("grounded",), na=("fit",))},
            {**_row("a", "z", False), "judge": {**_verdict(cost=0.25), "verdicts": None, "passed": None,
                                                 "error": "APITimeoutError: timed out"}},
            _row("a", "w", True)]  # judge off for this one
    s = model_summary(rows)
    assert s["judged"] == 2 and s["judge_pass"] == 0.5  # the unjudged and the error don't count
    assert s["judge_by_criterion"] == {"answered": 1.0, "fit": 1.0, "grounded": 0.5, "tone": 1.0, "language": 1.0}
    assert s["judge_cost_inr"] == round((0.5 + 0.5 + 0.25) / 3, 4)  # what judging cost, errors included
    assert s["pass_at_1"] == 0.75  # the rules' numbers are untouched by the judge
    out = summarize(rows)
    assert "| 50% |" in next(line for line in out.splitlines() if line.startswith("| a |"))
    assert "| a | 2 | 100% | 100% | 50% | 100% | 100% | ₹0.42 |" in out


def test_openai_models_need_their_key_and_answer_on_openai(monkeypatch) -> None:
    judge = models.JUDGES["gpt-6.2-sol"]
    monkeypatch.setattr(models, "settings", SimpleNamespace(openai_api_key="", model_prices={}))
    with pytest.raises(RuntimeError, match="openai.api-key"):
        models.client(judge)
    monkeypatch.setattr(models, "settings", SimpleNamespace(openai_api_key="sk-test", model_prices={}))
    assert str(models.client(judge).base_url).rstrip("/") == "https://api.openai.com/v1"
    assert models.Model("x", "v1", provider="sarvam").provider == "sarvam"


def test_models_must_be_known_and_use_sets_reasoning(monkeypatch) -> None:
    assert _models("sarvam-105b, gemma4") == ["sarvam-105b", "gemma4"]
    with pytest.raises(argparse.ArgumentTypeError):
        _models("gpt-4o")
    monkeypatch.setattr(agent, "settings", agent.settings)  # restored after the test
    client = models.use(models.MODELS["gemma4"])
    assert str(client.base_url).rstrip("/").endswith("/v2")
    assert agent.settings.reasoning_effort is None
    assert str(models.use(models.MODELS["sarvam-105b"]).base_url).rstrip("/").endswith("/v1")


def test_every_benchmark_and_customer_model_is_priced_in_the_config() -> None:
    """One price list (pricing.inr-per-million) for the service's traces and the evals' cost column."""
    for model in [*models.CUSTOMERS.values(), *models.JUDGES.values()]:  # every candidate is also a possible customer
        assert agent.settings.model_prices[model.id] == model.price
        assert all(p >= 0 for p in model.price)
    assert models.MODELS["gemma4"].price == (35, 10, 90)
    assert models.JUDGES["gpt-6.2-sol"].cost_inr(1000, 400, 100) == round((600 * 188 + 400 * 9.4 + 100 * 940) / 1e6, 10)


def test_judges_and_openai_customers_are_never_candidates() -> None:
    openai = {m.id for m in [*models.JUDGES.values(), *models.OPENAI_CUSTOMERS.values()]}
    assert not openai & set(models.MODELS)
    assert all(m.provider == "openai" and m.reasoning_effort for m in models.JUDGES.values())  # 6.2 Sol: never none
    with pytest.raises(RuntimeError, match="pricing.inr-per-million"):
        _ = models.Model("unpriced-model", "v2").price


def test_plan_interleaves_models_and_resume_skips_what_is_done() -> None:
    a, b = SimpleNamespace(name="a"), SimpleNamespace(name="b")
    full = _plan(2, ["m1", "m2"], [a, b], set())
    assert [(run, model, [s.name for s in todo]) for run, model, todo in full] == [
        (1, "m1", ["a", "b"]), (1, "m2", ["a", "b"]), (2, "m1", ["a", "b"]), (2, "m2", ["a", "b"])]
    # Stopped after m1's run 1 and m2's "a": resume plays only the rest, in the same order.
    done = {("m1", 1, "a"), ("m1", 1, "b"), ("m2", 1, "a")}
    rest = _plan(2, ["m1", "m2"], [a, b], done)
    assert [(run, model, [s.name for s in todo]) for run, model, todo in rest] == [
        (1, "m2", ["b"]), (2, "m1", ["a", "b"]), (2, "m2", ["a", "b"])]


def test_resume_keeps_only_this_runs_models_scenarios_and_repeats(tmp_path) -> None:
    path = tmp_path / "bench.jsonl"
    rows = [_row("m1", "x", True), _row("m2", "x", True), _row("m1", "gone", True), _row("m1", "x", True, run=4)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    args = SimpleNamespace(json=str(path), model=["m1"], repeat=3)
    kept = _previous(args, [SimpleNamespace(name="x")])
    assert [(r["model"], r["scenario"], r["run"]) for r in kept] == [("m1", "x", 1)]
    assert _previous(SimpleNamespace(json=str(tmp_path / "none.jsonl"), model=["m1"], repeat=3), []) == []


def test_every_scenario_has_one_category_and_every_listed_name_exists() -> None:
    names = {s.name for s in scenarios()}  # raises for a scenario no category lists
    listed = [n for group in CATEGORIES.values() for n in group]
    assert sorted(set(listed) - names) == [] and len(listed) == len(set(listed))


def test_a_run_judged_before_the_language_criterion_still_reports() -> None:
    old = _verdict()
    del old["verdicts"]["language"]
    s = model_summary([{**_row("a", "x", True), "judge": old}])
    assert s["judge_by_criterion"]["language"] is None and s["judge_by_criterion"]["tone"] == 1.0
