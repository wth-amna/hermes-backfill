"""Backfill: switch memory providers without Hermes forgetting you.

Registers `hermes backfill` (terminal) and `/backfill` (chat, status only).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
from typing import Any, Callable

from . import engine
from .engine import BackfillError

_CTX: Any = None  # PluginContext, kept for state and the LLM
_TASK_KEY = "backfill_check"
_LLM_TASK: str | None = None  # set by register() when the auxiliary task could be registered


# ── state ────────────────────────────────────────────────────────────────────

def _imported(provider: str) -> list[str]:
    return list(_CTX.state.get(engine.STATE_KEY_PREFIX + provider, []) or [])


def _sent_turns(provider: str) -> list[str]:
    return list(_CTX.state.get(engine.TURNS_KEY_PREFIX + provider, []) or [])


def _mark_done(provider: str):
    done, sent = _imported(provider), _sent_turns(provider)
    seen, seen_turns = set(done), set(sent)

    def mark(session: engine.SessionPlan) -> None:
        # every session of a compressed conversation counts as imported, and each sent turn's fingerprint is
        # kept so a later run never sends the same exchange again
        done.extend(i for i in session.ids if i not in seen)
        seen.update(session.ids)
        for key in (engine.turn_key(t) for t in session.turns):
            if key not in seen_turns:
                seen_turns.add(key)
                sent.append(key)
        _CTX.state.set(engine.STATE_KEY_PREFIX + provider, done)
        _CTX.state.set(engine.TURNS_KEY_PREFIX + provider, sent)
        _CTX.state.set("last_run:" + provider, engine.now())
    return mark


def _unmark(provider: str, sessions: list[engine.SessionPlan]) -> None:
    """Forget sessions marked in this run, so the next run sends them again."""
    ids = {i for s in sessions for i in s.ids}
    keys = {engine.turn_key(t) for s in sessions for t in s.turns}
    _CTX.state.set(engine.STATE_KEY_PREFIX + provider, [i for i in _imported(provider) if i not in ids])
    _CTX.state.set(engine.TURNS_KEY_PREFIX + provider, [k for k in _sent_turns(provider) if k not in keys])


# ── helpers ──────────────────────────────────────────────────────────────────

def _date(value: str) -> float:
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%d").timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}")


def _day(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "?"


def _session_db():
    from hermes_state import SessionDB
    return SessionDB(read_only=True)


def _on(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def _provider_hint(provider: str) -> str:
    """Provider-specific notes that change whether an import does anything, or how well it is recalled."""
    notes = []
    if provider == "holographic":
        from hermes_cli.config import load_config
        section = ((load_config().get("plugins") or {}).get("hermes-memory-store") or {})
        key = "hermes config set plugins.hermes-memory-store."
        if not _on(section.get("auto_extract", "false")):
            notes.append("Holographic only learns from conversation turns when auto_extract is on, and it is off.\n"
                         f"  Turn it on first:  {key}auto_extract true")
        if not _on(section.get("embeddings", "off")):
            notes.append(
                "Holographic will find imported facts only by matching words: \"which code editor do I use?\" misses\n"
                "  \"I use Neovim for all my coding\". Its search by meaning fixes that (in Backfill's test, reworded\n"
                "  questions went from 0/12 to 11/12). Turn it on before importing, so each fact gets its vector as\n"
                "  it is stored. With a free local model on Ollama:\n"
                f"    {key}embeddings on\n"
                f"    {key}embedding_url http://127.0.0.1:11434/v1\n"
                f"    {key}embedding_model qwen3-embedding:0.6b\n"
                "  Keep the model loaded (Ollama keep_alive -1): Holographic waits at most a few seconds per call.")
    if provider == "mnemosyne":
        from hermes_cli.config import load_config
        scope = str(((load_config().get("memory") or {}).get("mnemosyne") or {}).get("default_scope") or "session")
        if scope.strip().lower() != "global":
            notes.append(
                "Mnemosyne keeps each conversation's memories inside that conversation (default_scope: session),\n"
                "  so imported history will not be recalled in new chats. In Backfill's test, recall stayed 0/12 with\n"
                "  session scope and reached 11/12 with global scope. To make memories available in every chat\n"
                "  (this also applies to your live chats from now on):\n"
                "    hermes config set memory.mnemosyne.default_scope global")
    if provider in engine.NOTES_ONLY_PROVIDERS:
        notes.append(f"'{provider}' does not learn from conversations: it {engine.NOTES_ONLY_PROVIDERS[provider]}")
    if provider in engine.LLM_BACKED_PROVIDERS:
        notes.append(f"'{provider}' makes LLM calls when it processes turns, so this import has a cost.\n"
                     f"  Try --limit 3 first and check your provider's usage.")
    return "\n\nNote: ".join(notes)


def _print_plan(plan: engine.Plan) -> None:
    print(f"Target memory provider: {plan.provider}")
    if not plan.sessions:
        print("Nothing to import.")
    else:
        first, last = plan.sessions[0].started_at, plan.sessions[-1].started_at
        sources: dict[str, int] = {}
        for s in plan.sessions:
            sources[s.source or "unknown"] = sources.get(s.source or "unknown", 0) + 1
        print(f"Sessions to import: {len(plan.sessions)}  ({_day(first)} to {_day(last)})")
        print(f"Turns to send:      {plan.turn_count}")
        print("By source:          " + ", ".join(f"{k} {v}" for k, v in sorted(sources.items())))
    skipped = []
    if plan.skipped_imported:
        skipped.append(f"{plan.skipped_imported} already imported")
    if plan.skipped_source:
        skipped.append(f"{plan.skipped_source} cron/subagent")
    if plan.skipped_empty:
        skipped.append(f"{plan.skipped_empty} with no new user turns")
    if plan.skipped_copies:
        skipped.append(f"{plan.skipped_copies} copied turns (sent once)")
    if plan.skipped_live:
        skipped.append(f"{plan.skipped_live} started after the first import (the provider saw them live)")
    if skipped:
        print("Skipped:            " + ", ".join(skipped))


# ── commands ─────────────────────────────────────────────────────────────────

def _live_since(provider: str) -> float | None:
    return _CTX.state.get(engine.LIVE_KEY_PREFIX + provider)


def _cmd_import(args: argparse.Namespace) -> int:
    provider = engine.active_provider_name()
    started = engine.now()
    plan = engine.build_plan(_session_db(), provider, _imported(provider), since=args.since, until=args.until,
                             limit=args.limit, include_sources=args.include_source or (),
                             live_since=_live_since(provider), sent_turns=_sent_turns(provider))
    _print_plan(plan)
    hint = _provider_hint(provider)
    if hint:
        print("\nNote: " + hint)
    if args.dry_run or not plan.sessions:
        if args.dry_run:
            print("\nDry run: nothing was sent.")
        return 0

    pid = engine.gateway_pid()
    if pid:
        raise BackfillError(f"The Hermes gateway is running (pid {pid}) and may write to the same memory store. "
                            f"Stop it first (`hermes gateway stop`), then run Backfill again. A gateway that "
                            f"`hermes chat` started on its own also exits after about 10 idle minutes.")

    print(f"\nYour past turns will be sent to '{provider}'. If it is a cloud service, they leave this machine.")
    if not args.yes:
        if not sys.stdin.isatty():
            raise BackfillError("Not a terminal, so I can't ask for confirmation. Re-run with --yes.")
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1

    first_import = _live_since(provider) is None
    first_started = False

    def start() -> None:
        nonlocal first_started
        if first_import and not first_started:
            _CTX.state.set(engine.LIVE_KEY_PREFIX + provider, started)
            first_started = True

    def progress(n: int, total: int, s: engine.SessionPlan) -> None:
        print(f"  [{n}/{total}] {s.session_id}  {_day(s.started_at)}  {len(s.turns)} turns", flush=True)

    result, lost = _run_standard(plan, start, progress)
    if lost and result.unconfirmed:
        # the provider dropped queued writes while shutting down: sessions it never confirmed are not trusted
        rolled_back = result.unconfirmed
        _unmark(provider, rolled_back)
        if first_import and not _imported(provider):
            _CTX.state.set(engine.LIVE_KEY_PREFIX + provider, None)
        kept = len(result.done) - len(rolled_back)
        print(f"\nThe provider reported a problem while finishing its writes, so {len(rolled_back)} session(s) "
              f"were NOT marked as imported{f' ({kept} confirmed ones were kept)' if kept else ''}. "
              f"Run Backfill again to send them.\n  Provider said: {lost[0][:300]}")
        return 1
    print(f"\nImported {result.sessions_done} session(s), {result.turns_sent} turn(s) into '{provider}'.")
    if result.stopped_early:
        print("Stopped early: " + result.reason)
        return 1
    return 0


def _run_standard(plan: engine.Plan, start: Callable[[], None],
                  progress: Callable[[int, int, engine.SessionPlan], None]) -> tuple[engine.ImportResult, list[str]]:
    mark_done = _mark_done(plan.provider)
    if plan.provider == "hindsight":
        from . import hindsight_writer
        return hindsight_writer.run(plan, start, mark_done, progress), []
    with engine.import_manager(plan.provider) as (manager, warnings):
        start()
        result = engine.run_import(plan, manager, mark_done, progress=progress, warnings=warnings)
    # A shutdown message reporting nothing lost ("abandoning 0 pending ...") is not a loss.
    lost = [m for m in warnings.shutdown if not re.search(r"\b0 pending\b", m)]
    return result, lost


def _status_text() -> str:
    try:
        provider = engine.active_provider_name()
    except BackfillError as exc:
        return str(exc)
    done = _imported(provider)
    last = _CTX.state.get("last_run:" + provider)
    lines = [f"Target memory provider: {provider}",
             f"Sessions imported: {len(done)}",
             f"Last import: {_dt.datetime.fromtimestamp(last).strftime('%Y-%m-%d %H:%M') if last else 'never'}"]
    try:
        plan = engine.build_plan(_session_db(), provider, done, live_since=_live_since(provider),
                                 sent_turns=_sent_turns(provider))
        lines.append(f"Sessions remaining: {len(plan.sessions)} ({plan.turn_count} turns)")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Sessions remaining: unknown ({exc})")
    runs = (_CTX.state.get(engine.CHECK_KEY_PREFIX + provider) or {}).get("runs", [])
    for run in runs[-2:]:
        lines.append(f"Recall check ({run['label']}, {_day(run['time'])}): {run['hits']}/{run['total']}")
    return "\n".join(lines)


def _cmd_status(_args: argparse.Namespace) -> int:
    print(_status_text())
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    provider = engine.active_provider_name()
    key = engine.CHECK_KEY_PREFIX + provider
    saved = _CTX.state.get(key) or {}
    if args.questions:
        with open(args.questions, encoding="utf-8-sig") as fh:  # Windows editors may add a BOM
            items = [engine.CheckItem(q["question"], q["answer"]) for q in json.load(fh)]
    elif saved.get("items") and not args.new:
        # reuse the same questions so before/after are comparable
        items = [engine.CheckItem(q["question"], q["answer"]) for q in saved["items"]]
    else:
        plan = engine.build_plan(_session_db(), provider, (), include_sources=())
        if not plan.sessions:
            raise BackfillError("No past sessions to write questions from.")
        print(f"Writing {args.count} test questions from your history with your Hermes model...")
        items = engine.generate_items(_CTX.llm, plan.sessions, args.count, task=_LLM_TASK)
        if not items:
            raise BackfillError("The model did not produce usable questions. Try again or pass --questions FILE.")

    manager = engine.open_manager(provider, session_id="backfill-check")
    try:
        hits = engine.score_recall(manager, items)
    finally:
        manager.shutdown_all()

    label = args.label or ("after" if _imported(provider) else "before")
    for item in items:
        print(f"  {'✓' if item.hit else '✗'} {item.question}  (answer: {item.answer})")
        if args.verbose and not item.hit:
            shown = "\n".join("      " + line for line in (item.recalled or "(nothing recalled)").splitlines()[:8])
            print("    provider returned:\n" + shown)
    print(f"\nRecall ({label}): {hits}/{len(items)}")
    runs = saved.get("runs", [])
    previous = runs[-1] if runs else None
    if previous and previous.get("total") == len(items):
        print(f"Previous ({previous['label']}): {previous['hits']}/{previous['total']}")
    runs = (runs + [{"label": label, "time": engine.now(), "hits": hits, "total": len(items)}])[-10:]
    _CTX.state.set(key, {"items": [{"question": i.question, "answer": i.answer} for i in items], "runs": runs})
    return 0


# ── wiring ───────────────────────────────────────────────────────────────────

def _setup_cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true", help="Show what would be imported; send nothing")
    parser.add_argument("--since", type=_date, help="Only sessions started on or after YYYY-MM-DD")
    parser.add_argument("--until", type=_date, help="Only sessions started before YYYY-MM-DD "
                        "(use the day you switched providers)")
    parser.add_argument("--limit", type=int, help="Import at most N sessions this run")
    parser.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")
    parser.add_argument("--include-source", action="append", metavar="SOURCE",
                        help="Also import sessions from this source (cron, subagent, ...)")
    subs = parser.add_subparsers(dest="backfill_cmd")
    subs.add_parser("status", help="Show what has been imported and what is left")
    check = subs.add_parser("check", help="Score how well the provider recalls your history")
    check.add_argument("--questions", metavar="FILE", help="JSON list of {question, answer} to use")
    check.add_argument("--count", type=int, default=20, help="Questions to generate (default 20)")
    check.add_argument("--new", action="store_true", help="Write new questions instead of reusing the saved ones")
    check.add_argument("--label", help="Name this run (default: before or after)")
    check.add_argument("--verbose", "-v", action="store_true", help="Show what the provider returned for misses")


def _handle_cli(args: argparse.Namespace) -> int:
    try:
        sub = getattr(args, "backfill_cmd", None)
        if sub == "status":
            return _cmd_status(args)
        if sub == "check":
            return _cmd_check(args)
        return _cmd_import(args)
    except BackfillError as exc:
        print(f"backfill: {exc}", file=sys.stderr)
        return 2


def _slash(raw_args: str = "", **_kwargs: Any) -> str:
    return _status_text() + "\n\nRun imports from a terminal: hermes backfill --dry-run"


def register(ctx) -> None:
    global _CTX, _LLM_TASK
    _CTX = ctx
    # Our own model slot (auxiliary.backfill_check): same model as the agent by default, but with reasoning off,
    # so a local "thinking" model answers in seconds instead of thinking for minutes. Writing a question needs no
    # reasoning; the user can change it in config like any auxiliary task.
    try:
        ctx.register_auxiliary_task(
            _TASK_KEY, display_name="Backfill recall check",
            description="Writes test questions for `hermes backfill check`",
            defaults={"reasoning_effort": "none", "timeout": 240})
        _LLM_TASK = _TASK_KEY
    except Exception:  # noqa: BLE001 - older Hermes without auxiliary tasks: use the main model as is
        _LLM_TASK = None
    ctx.register_cli_command(
        name="backfill", help="Replay past sessions into the active memory provider",
        setup_fn=_setup_cli, handler_fn=_handle_cli,
        description="Switch memory providers without Hermes forgetting you: replays your past sessions "
                    "into the provider set in memory.provider. Start with: hermes backfill --dry-run")
    ctx.register_command("backfill", _slash, description="Show Backfill import status")
