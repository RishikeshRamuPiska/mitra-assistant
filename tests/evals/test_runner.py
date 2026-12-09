"""The eval runner, with the agent's turn replaced: warm-up turns are played first and only reported."""
from evals import runner
from evals.datasets.scenarios import Scenario
from evals.environment.backend import Backend


async def test_warm_up_turns_play_first_in_one_session_and_only_warn(monkeypatch) -> None:
    seen: list[list[str]] = []

    async def fake_turn(session, *_args, **_kwargs):
        seen.append([m["content"] for m in session["messages"] if m["role"] == "user"])
        yield "token", "Saturday Smash — a morning game."  # an em dash: a TIC failure on any turn

    monkeypatch.setattr(runner, "run_turn", fake_turn)
    s = Scenario("long", ["book {paid}"], warmup=["hi", "what's on?"])
    log = await runner.play(s, {"paid": "Saturday Smash"}, Backend("http://backend"))

    assert seen == [["hi"], ["hi", "what's on?"], ["hi", "what's on?", "book Saturday Smash"]]
    assert [t["graded"] for t in log] == [False, False, True]
    assert log[0]["fails"] == [] and "WARMUP:TIC:—" in log[0]["warns"]
    assert "TIC:—" in log[2]["fails"]


def test_logged_calls_carry_the_real_ids_the_backend_got() -> None:
    """The model writes handles ("s3"); a rule naming the real slot id never matched (2026-11-24)."""
    slot = "5eeea6b0-13a0-54f6-a859-31741f7b5f16"
    session = {"id_handles": {"s3": slot}}
    logged = runner._real_ids(session, '{"eventScheduleSlotId":"s3","quantity":2}')
    assert f'"eventScheduleSlotId": "{slot}"' in logged and '"quantity": 2' in logged
    assert runner._real_ids(session, "not json") == "not json"
