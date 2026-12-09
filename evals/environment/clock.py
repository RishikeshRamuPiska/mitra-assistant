"""The agent's "now" during an eval: the moment the catalogue snapshot was taken.

Search results are recorded for that moment ("this weekend" = the weekend after it), so a replay
days later has to tell the agent the same date, and treat the same slots as over.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentic.agents.assistant import agent
from agentic.agents.assistant.roles.customer import ui

IST = timezone(timedelta(hours=5, minutes=30), "IST")


def freeze(at: datetime) -> None:
    """Make `at` now for the agent's context message and for the presenters' slot checks."""
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206 (datetime.now's own signature)
            return at.astimezone(tz) if tz else at.astimezone(IST).replace(tzinfo=None)

    agent.datetime = Frozen
    ui._now = lambda: at.astimezone(IST).replace(tzinfo=None)
