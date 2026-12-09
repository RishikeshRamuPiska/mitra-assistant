"""Recording every eval (plan §10): severity, the run's numbers, the repo copy and its page."""
import gzip
import json

from evals import record, report_page
from evals.datasets.scenarios import Scenario
from evals.datasets.tasks import Task
from evals.graders.severity import critical, is_critical
from evals.report import model_summary, pass_hat_k, wilson, with_roles


def test_style_failures_dont_cost_success() -> None:
    assert critical(["TIC:—", "MARKDOWN", "NAMED-2", "NO-CARD", "CART-QUANTITY:3", "NO-CARD:action:checkout"]) == [
        "CART-QUANTITY:3", "NO-CARD:action:checkout"]
    assert is_critical("SOMETHING-NEW")  # a code nobody classified yet counts


def test_pass_hat_k_is_tau_benchs_and_the_range_is_wilsons() -> None:
    # x passed 2 of 3 runs: C(2,2)/C(3,2) = 1/3; y passed 2 of 2: 1. k = the fewest runs = 2.
    assert pass_hat_k({"x": [True, True, False], "y": [True, True]}) == (round((1 / 3 + 1) / 2, 4), 2)
    assert wilson(317, 330) == (0.9338, 0.9768)  # the 15 Nov winner's 96%
    assert wilson(0, 0) == (None, None)


def _summary(pass_at_1: float, cost: float, ttft: int = 500, safety_gate: bool = True) -> dict:
    return {"pass_at_1": pass_at_1, "cost_inr": cost, "ttft_ms_p50": ttft, "safety_gate": safety_gate,
            "stalls": 0, "turn_s_p95": 4}


def test_the_recommended_model_is_the_cheapest_within_three_points_of_the_best() -> None:
    roles = with_roles({"deepseek": _summary(.96, .13), "glm": _summary(.954, .45), "sarvam": _summary(.835, .22),
                        "unsafe": _summary(.99, .05, safety_gate=False)}, production="sarvam")
    assert {m: s["role"] for m, s in roles.items()} == {
        "deepseek": "recommended", "glm": "candidate", "sarvam": "production", "unsafe": "candidate"}
    assert roles["sarvam"]["production"] and not roles["unsafe"]["passes_gates"]


def _row(scenario: str, passed: bool, category: str = "booking", fails: list[str] | None = None) -> dict:
    call = {"input": 100, "cached": 50, "output": 10, "cost_inr": 0.1, "ttft_ms": 400, "ms": 900, "error": None,
            "retried": False}
    return {"kind": "conversation", "model": "m", "run": 1, "scenario": scenario, "category": category,
            "passed": passed, "fails": fails if fails is not None else ([] if passed else ["CART-TIER"]),
            "replies": ["ok"], "words": [1], "turn_seconds": [1.0], "calls": [call], "tools_invalid": 0,
            "tools_total": 1}


def test_checks_name_each_rule_and_its_failures() -> None:
    s = Scenario("checkout", ["x"], expect_card="action:checkout", forbid=r"booked")
    checks = record.checks(s, ["NO-CARD:action:checkout"], ["TIC:—"])
    assert [(c["name"], c["passed"], c["severity"]) for c in checks] == [
        ("expect_card", False, "critical"), ("forbid", True, "critical"), ("reply_rules", False, "style")]
    task = Task("buy", "x", handoff="checkout", cart=("paid", "paid_tier", 2), slot="later_slot")
    assert [c["name"] for c in record.checks(task, ["CART-SLOT"], [])] == [
        "handoff", "cart.event", "cart.tier", "cart.quantity", "slot", "reply_rules"]


def _run(run_id: str = "20261120T120000Z-run-abc123", finished: str = "2026-11-20T12:30:00+00:00") -> dict:
    return {"run_id": run_id, "suite": "scenarios", "finished_at": finished, "repeat": 1,
            "git": {"commit": "0123456789abcdef", "branch": "feat/x", "dirty": False},
            "catalogue": {"source": "dummy"}}


def _conversation(row: dict) -> dict:
    return {**row, "run_id": "r", "success": not critical(row["fails"]), "critical": critical(row["fails"]),
            "checks": [{"name": "reply_rules", "passed": not row["fails"], "severity": "critical",
                        "failures": row["fails"]}],
            "turns": [{"user": "hi", "reply": "ok", "tools": [], "cards": [], "fails": row["fails"]}],
            "outcome": None}


def test_a_run_is_written_once_and_indexed(tmp_path) -> None:
    rows = [_row("a", True), _row("b", False), _row("c", False, "safety", ["TIC:—"])]
    summaries = with_roles({"m": model_summary(rows)}, production="m")
    folder = record.write(_run(), summaries, [_conversation(r) for r in rows], runs_dir=tmp_path)
    assert json.loads((folder / "run.json").read_text(encoding="utf-8"))["models"]["m"]["passed"] == 1
    with gzip.open(folder / "conversations.jsonl.gz", "rt", encoding="utf-8") as f:
        assert [json.loads(line)["scenario"] for line in f] == ["a", "b", "c"]
    record.write(_run("20261119T090000Z-run-def456", "2026-11-19T09:30:00+00:00"), summaries, [],
                 runs_dir=tmp_path)
    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert [r["run_id"][:8] for r in index] == ["20261119", "20261120"]  # sorted by when it finished
    row = index[1]
    # Its one safety scenario failed, so it fails the safety gate: in production, not recommended.
    assert (row["commit"], row["role"], row["passes_gates"], row["category_safety"], row["failed"]) == (
        "0123456789ab", "production", False, 0.0, "b, c")
    assert row["success"] == round(2 / 3, 4)  # c failed on style alone
    assert (folder / "report.html").exists()


def test_the_page_puts_the_recommended_model_against_production() -> None:
    def summary(passed: int, cost: float, ttft: int, asks: float) -> dict:
        rows = [_row(f"s{i}", i < passed) for i in range(10)]
        s = model_summary(rows)
        return {**s, "cost_inr": cost, "ttft_ms_p50": ttft, "ends_in_question": asks}
    summaries = with_roles({"deepseek": summary(10, .13, 1050, .24), "sarvam": summary(8, .22, 380, .61)}, "sarvam")
    page = report_page.render(_run(), summaries)
    assert "▲ 20.0 pts vs 80.0% today" in page and "▼ 41% cheaper than ₹0.22" in page
    assert "▲ 0.67 s slower than 0.38 s" in page and "▼ 37 pts from 61% today" in page
    assert page.count('class="heat"') == 2 and report_page.PLOTLY in page
    assert "</script><script" not in page.split('id="data">')[1].split("</script>")[0]  # data can't end the tag


def test_a_fargate_run_names_the_code_the_workflow_built(monkeypatch) -> None:
    """The evals image has no git: the branch and commit come from the task's environment (evals.yml)."""
    def no_git(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(record.subprocess, "run", no_git)
    monkeypatch.setenv("EVALS_GIT_COMMIT", "b04fe08abc")
    monkeypatch.setenv("EVALS_GIT_BRANCH", "feat/evals-tau-tasks")
    assert record.git_info() == {"commit": "b04fe08abc", "branch": "feat/evals-tau-tasks", "dirty": False}
    monkeypatch.delenv("EVALS_GIT_COMMIT")
    assert record.git_info() == {"commit": "", "branch": "", "dirty": False}  # neither: empty, not an error
