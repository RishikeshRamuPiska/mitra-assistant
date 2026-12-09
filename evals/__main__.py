"""
Command line for the evals. Run from the repo root (needs SARVAM_API_KEY):

    PYTHONPATH=src python -m evals run --report eval-report.txt
    PYTHONPATH=src python -m evals run --only "checkout;price"
    PYTHONPATH=src python -m evals run --category "booking,safety"
    PYTHONPATH=src python -m evals snapshot evals/snapshots/catalogue-2026-11-15.json
    PYTHONPATH=src python -m evals run --replay evals/snapshots/catalogue-2026-11-15.json

The model benchmark (docs/MODEL_BENCHMARK_PLAN.md) runs every scenario `--repeat` times per model,
models interleaved, and appends one JSON line per conversation; `report` turns those into the tables:

    PYTHONPATH=src python -m evals run --replay evals/snapshots/catalogue-2026-11-15.json \
        --model sarvam-105b,glm5.3-flash --repeat 5 --json evals/results/benchmark.jsonl
    PYTHONPATH=src python -m evals report evals/results/benchmark.jsonl

A stopped benchmark (laptop asleep, Ctrl+C) continues where it left off: run the same command with
--resume, and every conversation already in the --json file is skipped and kept in the summary.

`tasks` plays the goal-based tasks instead (plan §4, the τ-bench method): a simulated customer with a
hidden goal chats with Mitra, and the chat is graded by its hand-off and cart. Same options, plus
--customer (default glm5.3; gpt-6.1-sol is OpenAI's, plan §11), which must not be one of the --model candidates:

    PYTHONPATH=src python -m evals tasks --replay evals/snapshots/catalogue-2026-11-15.json \
        --model deepseekv4.1-flash-1017,sarvam-105b --repeat 5 --json evals/results/tasks.jsonl

--dummy plays them against a made-up catalogue (evals/environment/dummy.py): every kind of experience a scenario
needs is in it, so nothing is skipped, and nothing goes to the network. It is the default: a run reads a real
catalogue only when --backend names an API (or --replay a snapshot of one):

    PYTHONPATH=src python -m evals run --dummy
    PYTHONPATH=src python -m evals tasks --dummy --model sarvam-105b

With openai.api-key set, an OpenAI model also judges every conversation (evals/graders/judge.py, plan §11):
--judge picks it (default gpt-6.2-sol), --judge none turns it off. Its verdicts are reported next to the rules'.

`run` prints one line per scenario and a summary, and exits 1 on a failed check. `snapshot` saves
the public catalogue (no model calls); `run --replay` then answers from it, as of when it was taken.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import nullcontext
from datetime import UTC, datetime

import httpx
from openai import AsyncOpenAI
from opentelemetry.sdk.trace import TracerProvider

from agentic.agents.assistant.roles.customer.tools import backend
from agentic.core.config import settings
from agentic.core.session import audit
from evals import langfuse, metrics, record, share
from evals.datasets.catalogue import pick_catalogue
from evals.datasets.scenarios import CATEGORIES, Scenario, scenarios
from evals.datasets.tasks import Task, tasks
from evals.environment import clock
from evals.environment.backend import DEFAULT_BACKEND, Backend
from evals.environment.crawl import crawl
from evals.graders import judge
from evals.graders.reply import OFFER_RE
from evals.graders.scenario import check_scenario
from evals.graders.severity import critical
from evals.graders.task import check_customer, check_task
from evals.models import CUSTOMERS, JUDGES, MODELS, Model, use
from evals.models import client as model_client
from evals.report import by_model, load, model_summary, summarize, with_roles
from evals.runner import play, play_task

# Played once per model before measuring, so no model pays for a cold prompt cache the others don't.
_WARM_UP = Scenario("warm-up", ["What's happening this weekend?"])


def connect(backend_url: str, replay: str | None = None, dummy: bool = False) -> Backend:
    """The backend the agent will call, and the clock it will read."""
    async def no_audit(*_args: object, **_kwargs: object) -> None:  # audit writes go to Redis
        return None

    audit.write = no_audit
    api = Backend(backend_url)
    if dummy:
        api.use_dummy()
        print(f"Dummy catalogue (evals/environment/dummy.py), as of {api.taken_at:%a %Y-%m-%d %H:%M} IST")
    elif replay:
        api.load(replay)
        print(f"Replaying {replay}: {len(api.cache)} reads, taken {api.taken_at:%a %Y-%m-%d %H:%M} IST")
    clock.freeze(api.taken_at)  # recording too: one "now" for the whole run
    backend._client = httpx.AsyncClient(base_url="http://backend", transport=httpx.MockTransport(api.handle))
    return api


async def close(api: Backend, save_to: str | None) -> None:
    if api.late:
        print(f"{len(api.late)} reads weren't in the snapshot: fetched live and added to it")
    if save_to and (api.late or not api.replaying):
        api.save(save_to)
        print(f"Snapshot {save_to}: {len(api.cache)} reads")
    await api.upstream.aclose()


async def snapshot(args: argparse.Namespace) -> int:
    api = connect(args.backend, dummy=args.dummy)
    await crawl(api)
    await pick_catalogue(api)
    print(f"{len(api.events)} experiences seen (clubs' past ones too), {len(api.tiers)} ticket tiers, "
          f"{len(api.clubs)} clubs")
    await close(api, args.file)
    return 0


def _chosen(args: argparse.Namespace, picks: dict[str, str]) -> tuple[list[Scenario | Task], list[str]]:
    only = {name.strip() for name in args.only.split(";")} if args.only else None
    categories = {c.strip() for c in args.category.split(",")} if args.category else None
    chosen, skipped = [], []
    for s in tasks() if args.command == "tasks" else scenarios():
        if (only and s.name not in only) or (categories and s.category not in categories):
            continue
        missing = [n for n in s.needs if n not in picks]
        if missing:
            skipped.append(f"{s.name} (no {', '.join(missing)} live)")
        else:
            chosen.append(s)
    return chosen, skipped


def _plan(repeat: int, models: list[str], chosen: list[Scenario | Task],
          done: set[tuple[str, int, str]]) -> list[tuple[int, str, list[Scenario]]]:
    """(run, model, scenarios still to play), in play order. Models are interleaved run by run, so a slow
    hour on Sarvam's side doesn't land on one model; `done` (model, run, scenario) is what --resume skips."""
    plan = []
    for run_no in range(1, repeat + 1):
        for model in models:
            todo = [s for s in chosen if (model, run_no, s.name) not in done]
            if todo:
                plan.append((run_no, model, todo))
    return plan


def _previous(args: argparse.Namespace, chosen: list[Scenario | Task]) -> list[dict]:
    """The conversations the --json file already holds for this run's models, scenarios and repeats."""
    if not os.path.exists(args.json):
        return []
    names = {s.name for s in chosen}
    return [r for r in load([args.json])
            if r["model"] in args.model and r["scenario"] in names and r["run"] <= args.repeat]


async def run(args: argparse.Namespace) -> int:
    started = datetime.now(UTC)
    run_id = record.new_run_id(args.command, started)
    api = connect(args.backend, args.replay, args.dummy)
    picks = await pick_catalogue(api)
    print(f"Catalogue from {'the dummy' if args.dummy else args.backend}: {json.dumps(picks, ensure_ascii=False)}")
    provider = metrics.install()
    chosen, skipped = _chosen(args, picks)
    run = _run_meta(args, run_id, started, picks, api)
    judge_model, judge_client = _judge(args)
    run["judge"] = judge_model.id if judge_model else None
    experiments = None if args.no_publish else _experiments(provider, run, chosen)
    benchmark = len(args.model) > 1 or args.repeat > 1 or bool(args.json)
    previous = _previous(args, chosen) if args.resume else []
    if args.resume:
        print(f"Resuming {args.json}: {len(previous)} conversations already there, kept in the summary")
    done = {(r["model"], r["run"], r["scenario"]) for r in previous}
    lines, rows, warmed, conversations = [], list(previous), set(), []
    sink = open(args.json, "a", encoding="utf-8") if args.json else None
    try:
        for run_no, model, todo in _plan(args.repeat, args.model, chosen, done):
            client = use(MODELS[model])
            tag = f"[{model} #{run_no}] " if benchmark else ""
            if benchmark and model not in warmed:  # once per model per process, resumed ones too
                await play(_WARM_UP, picks, api, client=client, model=model)
                metrics.take()
                warmed.add(model)
            for s in todo:
                extra, end, outcome = {}, "", None
                # With Langfuse, the conversation is one trace in this model and repeat's experiment; repeats after
                # --publish-repeats stay in the run's own record only (each trace is ~18 Langfuse units).
                publish = experiments and run_no <= args.publish_repeats
                with experiments.conversation(s, model, run_no) if publish else nullcontext() as graded:
                    if isinstance(s, Task):
                        log, outcome = await play_task(s, picks, api, CUSTOMERS[args.customer], client=client,
                                                       model=model)
                        fails = check_task(s, log, outcome, picks)
                        errors = check_customer(s, log, outcome)
                        extra = {"discarded": bool(errors), "customer_errors": errors, "handoff": outcome["handoff"],
                                 "ended_by": outcome["ended_by"], "customer_cost_inr": outcome["customer_cost_inr"]}
                        end = _ending(outcome, errors)
                    else:
                        log = await play(s, picks, api, client=client, model=model)
                        fails = check_scenario(s, log, picks)
                    own, turn_fails = list(fails), [f for t in log for f in t["fails"]]
                    fails = own + turn_fails
                    # A discarded task says nothing about Mitra: not worth a verdict.
                    verdict = (await judge.review(log, judge_model, judge_client)
                               if judge_model and not extra.get("discarded") else None)
                    spans = metrics.take()
                    invalid, tools = metrics.tool_errors(spans)
                    row = {"kind": "conversation", "model": model, "run": run_no, "scenario": s.name,
                           "category": s.category, "passed": not fails, "fails": fails,
                           "replies": [t["reply"] for t in log], "words": [t["words"] for t in log],
                           "turn_seconds": [t["seconds"] for t in log], "calls": metrics.calls(spans),
                           "tools_invalid": invalid, "tools_total": tools, **extra,
                           **({"judge": verdict} if verdict else {})}
                    conversation = {**row, "run_id": run_id, "success": not critical(fails),
                                    "critical": critical(fails), "checks": record.checks(s, own, turn_fails),
                                    "picks": {n: picks.get(n) for n in s.needs}, "turns": log, "outcome": outcome}
                    if graded:
                        graded(conversation)
                rows.append(row)
                conversations.append(conversation)
                if sink:
                    sink.write(json.dumps(row, ensure_ascii=False) + "\n")
                    sink.flush()
                word = "DISCARDED" if extra.get("discarded") else "FAIL" if fails else "ok  "
                detail = extra.get("customer_errors") or fails
                judged = _judged(row.get("judge"))
                print(f"{tag}{word} {s.name}{'  ' + ', '.join(detail) if detail else ''}{judged}", flush=True)
                lines.append(f"\n### {tag}{s.name}{'  ' + word + ' ' + ', '.join(detail) if detail else ''}{judged}")
                speaker = "CUSTOMER" if isinstance(s, Task) else "USER"
                for t in log:
                    lines.append(f"\n{speaker}{'' if t['graded'] else ' (warm-up)'}: {t['user']}\n"
                                 f"  tools={t['tools']} cards={t['cards']} words={t['words']} "
                                 f"t={t['seconds']}s fails={t['fails']} warns={t['warns']}\n"
                                 f"  calls={t['calls']}\n  results={t['results']}\nASSISTANT: {t['reply']}")
                if end:
                    lines.append(end)
                if (row.get("judge") or {}).get("verdicts"):
                    lines += [f"JUDGE {c}: {v['verdict']} ({v['reason']})" for c, v in row["judge"]["verdicts"].items()]
    finally:
        if sink:
            sink.close()

    discarded = [r for r in rows if r.get("discarded")]
    rows = [r for r in rows if not r.get("discarded")]  # the customer's mistake says nothing about Mitra
    failed = sum(not r["passed"] for r in rows)
    summary = [f"\n{len(rows) - failed} passed, {failed} failed, {len(skipped)} skipped"
               + (f", {len(discarded)} discarded for the customer's mistakes" if discarded else "")]
    customer_costs = [r["customer_cost_inr"] for r in rows + discarded if "customer_cost_inr" in r]
    if customer_costs:
        summary.append(f"Customer model ({args.customer}): ₹{sum(customer_costs) / len(customer_costs):.2f} a chat")
    if verdicts := [r["judge"] for r in rows if r.get("judge")]:
        spent, unjudged = sum(v["cost_inr"] for v in verdicts), [v["error"] for v in verdicts if v["error"]]
        tokens = [v["tokens"] for v in verdicts if v.get("tokens")]
        read, cached = sum(t["input"] for t in tokens), sum(t["cached"] for t in tokens)
        summary.append(f"Judge ({run['judge']}): ₹{spent / len(verdicts):.2f} a chat, ₹{spent:.0f} in all"
                       + (f", {100 * cached // read}% of its input from cache" if read else "")
                       + (f"; {len(unjudged)} without a verdict (first: {unjudged[0]})" if unjudged else ""))
    replies = [t for r in rows for t in r["replies"] if t.strip()]
    if replies:
        asks = sum(r.rstrip().endswith("?") for r in replies)
        offers = sum(bool(OFFER_RE.search(r)) for r in replies)
        summary.append(f"Replies ending in a question: {asks}/{len(replies)} ({100 * asks // len(replies)}%); "
                       f"saying 'want me to / would you like me to': {offers} ({100 * offers // len(replies)}%)")
    if skipped:
        summary.append("Skipped: " + "; ".join(skipped))
    words = [w for r in rows for w in r["words"] if w]
    seconds = [s for r in rows for s in r["turn_seconds"]]
    if words:
        summary.append(f"Median reply {sorted(words)[len(words) // 2]} words (max {max(words)}); "
                       f"median turn {sorted(seconds)[len(seconds) // 2]}s (max {max(seconds)}s)")
    if rows:
        summary.append("\n" + summarize(rows))
    print("\n".join(summary))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(f"Catalogue: {json.dumps(picks, ensure_ascii=False)}\n" + "\n".join(lines + summary) + "\n")
    notes, langfuse_note = [], None
    if experiments:
        try:
            accepted, rejected = experiments.close()
            langfuse_note = (f"{experiments.base_url}, dataset `{experiments.dataset}`, "
                             f"{len(experiments.names)} experiment(s) for run `{run_id}`")
            kept_out = len(conversations) - experiments.traces
            notes.append(f"Langfuse ({experiments.base_url}): {experiments.traces} traces, {accepted} scores"
                         + (f" ({kept_out} conversations of repeats after #{args.publish_repeats} kept out)"
                            if kept_out else "")
                         + (f", {rejected} rejected ({'; '.join(experiments.api.rejected[:3])})" if rejected else "")
                         + f"; dataset `{experiments.dataset}` ({experiments.items_written} items written), "
                         f"experiments {', '.join(f'`{n}`' for n in sorted(experiments.names))}")
        except httpx.HTTPError as e:  # the traces went; the run's record has every check anyway
            notes.append(f"Langfuse: scores not sent ({e})")
    if rows:
        summaries = with_roles({model: model_summary(r) for model, r in by_model(rows).items()}, settings.model)
        run |= {"finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "counts": {"conversations": len(rows), "skipped": skipped, "discarded": len(discarded)}}
        if not args.no_record:
            folder = record.write(run, summaries, conversations)
            notes.append(f"Record: {folder} (report.html is the run's page)")
        if settings.evals_slack_webhook_url:
            try:
                share.notify(settings.evals_slack_webhook_url, share.message(run, summaries, langfuse_note))
                notes.append("Slack: told")
            except httpx.HTTPError as e:
                notes.append(f"Slack: not told ({e})")
    print("\n".join(notes))
    await close(api, args.record or args.replay)
    return 1 if failed else 0


def _run_meta(args: argparse.Namespace, run_id: str, started: datetime, picks: dict[str, str], api: Backend) -> dict:
    """What a run tested, on what: kept in its repo copy and on its Langfuse experiments."""
    source = "dummy" if args.dummy else "replay" if args.replay else "live"
    return {"run_id": run_id, "suite": "tasks" if args.command == "tasks" else "scenarios",
            "started_at": started.isoformat(timespec="seconds"), "git": record.git_info(), "models": args.model,
            "customer": args.customer if args.command == "tasks" else None, "repeat": args.repeat, "only": args.only,
            "category": args.category,
            "catalogue": {"source": source, "file": args.replay, "backend": None if args.dummy else args.backend,
                          "taken_at": api.taken_at.isoformat(timespec="seconds"), "picks": picks},
            "settings": {"production_model": settings.model, "search_max_size": settings.search_max_size,
                         "keep_tool_results": settings.keep_tool_results}}


def _judge(args: argparse.Namespace) -> tuple[Model | None, AsyncOpenAI | None]:
    """This run's judge (evals/graders/judge.py) and its client; None, and a note why, when it's off."""
    if args.judge == "none":
        print("Judge: off (--judge none)")
        return None, None
    if not settings.openai_api_key:
        print("Judge: off (openai.api-key isn't set)")
        return None, None
    model = JUDGES[args.judge]
    model.price  # noqa: B018 -- fail before the run, not after it, when the judge has no price
    print(f"Judge: {model.id} (reasoning {model.reasoning_effort})")
    return model, model_client(model, max_retries=2)


def _judged(verdict: dict | None) -> str:
    """The judge's word on one conversation, for its line."""
    if not verdict:
        return ""
    if verdict["error"]:
        return "  · judge: no verdict"
    return f"  · judge: {'ok' if verdict['passed'] else ', '.join(verdict['failed'])}"


def _experiments(provider: TracerProvider, run: dict, chosen: list) -> langfuse.Experiments | None:
    """This run's Langfuse experiments, when its keys are set (evals/langfuse.py); else None, and a note why."""
    if (cfg := langfuse.config()) is None:
        print("Langfuse: not sent (LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY aren't set)")
        return None
    try:
        experiments = langfuse.Experiments(langfuse.API(cfg), provider, run, chosen)
    except httpx.HTTPError as e:  # wrong keys or region: the run goes on, recorded in the repo as always
        print(f"Langfuse: not sent ({e})")
        return None
    langfuse.attach(provider, cfg)
    print(f"Langfuse: {cfg.base_url}, dataset {experiments.dataset} ({len(chosen)} items)")
    return experiments


def _ending(outcome: dict, errors: list[str]) -> str:
    """Where a task's chat ended, for the transcript."""
    cart = outcome["cart"] or {}
    lines = [(t.get("ticketTierName"), t.get("quantity")) for t in cart.get("cartTicketTiers") or []]
    return (f"\nEND: by {outcome['ended_by']}, hand-off {outcome['handoff']}, cart {lines} for "
            f"{cart.get('eventTitle')}, budget {outcome['limit']}, goodbye {outcome['goodbye']!r}"
            + (f", CUSTOMER ERRORS {', '.join(errors)}" if errors else ""))


async def report(args: argparse.Namespace) -> int:
    print(summarize(load(args.files)))
    return 0


def _models(value: str) -> list[str]:
    names = [m.strip() for m in value.split(",") if m.strip()]
    unknown = [m for m in names if m not in MODELS]
    if unknown or not names:
        raise argparse.ArgumentTypeError(f"unknown model {unknown}; known: {', '.join(MODELS)}")
    return names


def _play_options(sub: argparse.ArgumentParser) -> None:
    """The options `run` and `tasks` share."""
    sub.add_argument("--backend", default=DEFAULT_BACKEND, help="API base for the public reads")
    sub.add_argument("--report", help="write every conversation to this file")
    sub.add_argument("--only", help="scenario or task names separated by ';' (names contain commas)")
    sub.add_argument("--category", help=f"categories separated by ',': {', '.join(CATEGORIES)}")
    sub.add_argument("--model", type=_models, default=[settings.model],
                     help=f"chat models separated by ',' (default: chat.model): {', '.join(MODELS)}")
    sub.add_argument("--repeat", type=int, default=1, help="play every scenario this many times per model")
    sub.add_argument("--json", metavar="FILE", help="append one JSON line per conversation (for `report`)")
    sub.add_argument("--resume", action="store_true",
                     help="skip conversations the --json file already has (a stopped run picks up from there)")
    source = sub.add_mutually_exclusive_group()
    source.add_argument("--record", metavar="FILE", help="also save every public read to FILE as a snapshot")
    source.add_argument("--replay", metavar="FILE", help="answer public reads from a snapshot, as of its time")
    sub.add_argument("--no-record", action="store_true",
                     help="don't write the run's record and page to evals/runs/ (a quick local try)")
    sub.add_argument("--no-publish", action="store_true",
                     help="don't send the run to Langfuse as experiments (evals/langfuse.py)")
    sub.add_argument("--publish-repeats", type=int, default=1, metavar="N",
                     help="send only the first N repeats to Langfuse (default 1): every conversation is ~18 units "
                          "there, and the plan has 50k a month. The run's record and page keep every repeat"),
    source.add_argument("--dummy", action="store_true",
                        help="answer public reads from the made-up catalogue (evals/environment/dummy.py): every "
                             "kind of experience the scenarios need, no network")
    sub.add_argument("--judge", default="gpt-6.2-sol", choices=[*JUDGES, "none"],
                     help="the OpenAI model that judges every conversation (evals/graders/judge.py); needs "
                          "openai.api-key, else it's off")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="play the scenarios and check every reply")
    tasks_parser = commands.add_parser("tasks", help="play the goal-based tasks with a simulated customer")
    for sub in (run_parser, tasks_parser):
        _play_options(sub)
    tasks_parser.add_argument("--customer", default="glm5.3", choices=list(CUSTOMERS),
                              help="the model that plays the customer (never one of --model)")
    snapshot_parser = commands.add_parser("snapshot", help="save the public catalogue for replays (no model calls)")
    snapshot_parser.add_argument("file", help="where to write it, e.g. evals/snapshots/catalogue-<date>.json")
    snapshot_parser.add_argument("--backend", default=DEFAULT_BACKEND, help="API base to read from")
    snapshot_parser.add_argument("--dummy", action="store_true",
                                 help="write the made-up catalogue's reads instead, to look through")
    report_parser = commands.add_parser("report", help="per-model tables from `run --json` files (no model calls)")
    report_parser.add_argument("files", nargs="+", help="JSON lines files written by `run --json`")
    args = parser.parse_args()
    if hasattr(args, "dummy") and not args.dummy and not getattr(args, "replay", None) and not args.backend:
        args.dummy = True  # no real API named: the made-up catalogue
    if args.command in ("run", "tasks") and args.resume and not args.json:
        parser.error("--resume needs --json FILE: that's where the finished conversations are")
    if args.command == "tasks" and args.customer in args.model:
        parser.error(f"--customer {args.customer} is also a --model: it would favour its own style")
    if args.command == "tasks" and args.customer == args.judge:
        parser.error(f"--customer {args.customer} is also the --judge: it would judge a chat it wrote half of")
    if args.command == "tasks" and CUSTOMERS[args.customer].provider == "openai" and not settings.openai_api_key:
        parser.error(f"--customer {args.customer} needs openai.api-key (OPENAI_API_KEY)")
    sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run({"run": run, "tasks": run, "snapshot": snapshot, "report": report}[args.command](args))


if __name__ == "__main__":
    raise SystemExit(main())
