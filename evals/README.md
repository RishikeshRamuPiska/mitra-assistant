# Evals

Whole conversations through Mitra's real prompt, model, agent loop, executor gates and presenters,
each reply scored by rules. Used to catch regressions before a prompt or code change ships, and to
compare chat models ([docs/MODEL_BENCHMARK_PLAN.md](../docs/MODEL_BENCHMARK_PLAN.md)).

Not part of the service image or of `pytest`: a run calls the Sarvam model (by default against the made-up catalogue in `environment/dummy.py`).

## Run

From the repo root, with `SARVAM_API_KEY` in `.env`:

```bash
PYTHONPATH=src python -m evals run --dummy                        # every scenario, made-up catalogue
PYTHONPATH=src python -m evals run --only "checkout;decline checkout"
PYTHONPATH=src python -m evals run --report eval-report.txt       # full transcripts to a file
```

It prints one line per scenario and a summary, and exits 1 if any scenario failed.

## Snapshots: the same catalogue for every run

With `--backend <url>` public reads go to a live API, so two runs a day apart see different events. Runs
that must be compared (models in a benchmark) replay a frozen snapshot instead:

```bash
PYTHONPATH=src python -m evals snapshot evals/snapshots/catalogue-2026-11-07.json   # no model calls
PYTHONPATH=src python -m evals run --replay evals/snapshots/catalogue-2026-11-07.json
```

- `snapshot` crawls the whole public catalogue through the agent's own tool functions:
  - every live event's page, ticket tiers and "more like this";
  - every club's profile and events;
  - searches by each date window and sort, and by each event's title.
- `run --replay` answers every public read from the file. The agent's clock is set to the moment the
  snapshot was taken, so "this weekend" means the same days whenever the replay runs.
- A read the snapshot lacks (a model searching with new free text) is fetched live and added to the
  file. The run prints how many; a high number means the snapshot needs taking again.
- `run --record FILE` saves the reads of a normal run instead of crawling.
- Snapshots and results are real catalogue data and stay out of git (`evals/snapshots/`, `evals/results/`).
- Read keys include the request body, so `search.max-size` must be the same when replaying as when
  the snapshot was taken.

## Layout

| Path | What it is |
|---|---|
| `datasets/scenarios.py` | The scripted conversations: the user's turns and what must or must not happen |
| `datasets/catalogue.py` | Picks the experiences a run talks about (`{paid}`, `{open_rsvp}`, …) from the catalogue |
| `environment/backend.py` | The backend the agent calls: public reads go to the made-up catalogue, a real API or a snapshot, anything personal (cart, bookings, RSVP) is made up here, so no real user is touched |
| `environment/dummy.py` | The made-up Hyderabad catalogue the evals use by default |
| `environment/crawl.py` | Reads the whole public catalogue into a snapshot |
| `environment/clock.py` | Sets the agent's "now" to the snapshot's time |
| `graders/reply.py` | Rules every reply must keep: made-up amounts, wrong day or time, invented scarcity, leaked handles, markdown… |
| `graders/scenario.py` | Rules for a whole conversation: expected or forbidden cards, tools, tool arguments and words |
| `graders/task.py` | Goal-based tasks: where the chat ended (hand-off, cart), and the simulated customer's own mistakes |
| `graders/judge.py` | The LLM judge (OpenAI, needs `OPENAI_API_KEY`): answered, fit, grounded, tone, beside the rules ([plan §11](../docs/MODEL_BENCHMARK_PLAN.md)) |
| `runner.py` | Plays one scenario through `run_turn` and logs tools, cards, reply and failures per turn |
| `__main__.py` | The command line |

Grader unit tests live in `tests/evals/` and run with the normal `pytest`.

The same runs can be started on a GitHub runner with `.github/workflows/evals.yml` (manual dispatch); the run's files are
a workflow artifact.

## What "pass" means

A scenario passes when no rule failed on any of its turns. The judge's verdicts are reported next to that, in
their own column, and never change it. Warnings (`LONG`, `OFFER`, `MULTI-Q`) are
reported and never fail it. A pass means no rule caught a problem: a mistake no rule looks for passes.

## Adding a scenario

Add a `Scenario(...)` to `datasets/scenarios.py`. Use `needs=` for a catalogue pick it talks about;
a scenario whose pick isn't live is skipped, not failed. To test something deep in a conversation, put
the earlier user lines in `warmup=`: they're played live through the same session, but only `turns`
are graded, and a rule broken during the warm-up is reported as a `WARMUP:` warning. If it needs a new rule, add it to
`graders/` with a unit test in `tests/evals/`.
