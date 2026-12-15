"""Observe ordinary Hindsight writes without replacing Hermes's session or turn hooks."""
from __future__ import annotations

import logging
import time
from collections import Counter
from contextlib import ExitStack
from typing import Any, Callable

from . import engine
from .engine import BackfillError
from .hindsight_support import observe


def is_notice(record: logging.LogRecord, message: str) -> bool:
    """Only exempt known writer notices. A rejection can itself contain the word 'retrying'."""
    if record.levelno != logging.WARNING or "hindsight" not in record.name.lower():
        return False
    if record.funcName == "_check_api_supports_update_mode_append":
        return "Falling back to per-process document_id" in message
    if record.funcName == "_write":
        return ("keeps no document text, so it cannot append to a session document" in message
                and "retaining each batch of turns as its own document" in message)
    return (record.funcName == "_run_retains" and message.startswith("Hindsight retain failed (attempt ")
            and "will resend it with the next retain" in message)


class _Receipts:
    """The writer discards return values. Count distinct successful jobs, never their text.

    Provider 1.2.4 supplies a fixed operation ID per job and bank even for synchronous
    calls (where the SDK omits it). Only the writer updates these fields. Read them
    after the queue drains, or after the writer exits for a final synchronous retry.
    """
    def __init__(self, provider: Any, session: engine.SessionPlan):
        self.provider = provider
        self.session_id = session.session_id
        self.turns = len(session.turns)
        self.every = getattr(provider, "_retain_every_n_turns", None)
        self.banks = tuple(getattr(provider, "_write_bank_ids", ()))
        self.asynchronous = getattr(provider, "_retain_async", None)
        if (type(self.every) is not int or self.every < 1 or not self.banks
                or type(self.asynchronous) is not bool or not hasattr(provider, "_retain_backlog")
                or not hasattr(provider, "_turn_counter")
                or not callable(getattr(provider, "_wait_for_retains_drained", None))
                or (self.asynchronous and not callable(getattr(provider, "_run_hindsight_operation", None)))):
            raise BackfillError("Cannot verify this Hindsight writer. Check the installed provider version.")
        self.jobs: set[tuple[str, str]] = set()
        self.invalid = False

    def receive(self, response, *args, **kwargs) -> None:
        # A malformed receipt must never turn a completed call into a writer retry.
        try:
            self._record(response, *args, **kwargs)
        except Exception:
            self.invalid = True

    def _record(self, response, item, *, bank_id, operation_id=None, retain_async=None, **kwargs) -> None:
        ids = set(getattr(response, "operation_ids", None) or ())
        if op := getattr(response, "operation_id", None):
            ids.add(op)
        if (not operation_id or retain_async is not self.asynchronous
                or item.get("metadata", {}).get("session_id") != self.session_id
                or getattr(response, "success", None) is not True or getattr(response, "bank_id", None) != bank_id
                or getattr(response, "items_count", None) != 1
                or getattr(response, "var_async", None) is not self.asynchronous
                or ids != ({operation_id} if self.asynchronous else set())):
            self.invalid = True
            return
        self.jobs.add((bank_id, operation_id))

    def complete(self) -> bool:
        count = (self.turns + self.every - 1) // self.every
        return (not self.invalid and not self.provider._retain_backlog
                and Counter(bank for bank, _ in self.jobs) == {bank: count for bank in self.banks})

    def settled(self) -> bool:
        # The provider's recall barrier also considers failed and evicted operations
        # finished. Require an explicit completion from the same bank before shutdown.
        if not self.complete():
            return False
        if not self.asynchronous:
            return True
        # A flush on switch queues its tail without adding it to the recall
        # barrier. Allow those operations to finish on one bounded budget.
        deadline = time.monotonic() + max(300.0, 120.0 * self.turns)
        for bank, op in self.jobs:
            while True:
                try:
                    status = self.provider._run_hindsight_operation(
                        lambda client, b=bank, key=op: client.operations.get_operation_status(bank_id=b, operation_id=key))
                except Exception:
                    return False
                if getattr(status, "operation_id", None) != op:
                    return False
                state = getattr(status, "status", None)
                if state == "completed":
                    break
                if state not in ("pending", "processing") or time.monotonic() >= deadline:
                    return False
                time.sleep(0.5)
        return True


def _session(session: engine.SessionPlan, start: Callable[[], None]) -> tuple[bool, bool]:
    """Give each session its own writer. A legacy switch flushes the *previous*
    document again, attributing its failures to the next session. A fresh manager
    also makes the shutdown retry part of the session that actually owns it.
    """
    with ExitStack() as observer, engine.import_manager("hindsight") as (manager, warnings):
        provider = next(p for p in manager.providers if p.name == "hindsight")
        receipts = _Receipts(provider, session)
        observer.enter_context(observe(provider, "_retain_batch", receipts.receive))
        before = len(warnings.records)
        start()
        # Stage the ordinary callback until we have the writer's receipts.
        staged = []
        result = engine.run_import(engine.Plan("hindsight", [session]), manager, staged.append, warnings=warnings)
        if result.stopped_early or not staged or getattr(provider, "_turn_counter", None) != receipts.turns:
            return False, False
        # A {session} bank template resolves at on_session_switch, after initialization.
        receipts.banks = tuple(provider._write_bank_ids)
        if receipts.turns % receipts.every:
            # The last batch is still buffered. Use the normal boundary hook and
            # wait for it here, before the provider's short shutdown deadline.
            manager.on_session_switch("backfill", reset=True)
            if not provider._wait_for_retains_drained(max(300.0, 120.0 * receipts.turns)):
                return False, False
        retrying = bool(provider._retain_backlog)
        if not retrying and not receipts.settled():
            return False, False

    writer = getattr(provider, "_writer_thread", None)
    if (warnings.since(before) or writer is None or writer.is_alive()
            or (retrying and receipts.asynchronous) or not receipts.complete()):
        return False, False
    return True, retrying


def run(plan: engine.Plan, start: Callable[[], None], mark_done: Callable[[engine.SessionPlan], None],
        progress: Callable[[int, int, engine.SessionPlan], None]) -> engine.ImportResult:
    result = engine.ImportResult()
    total = len(plan.sessions)
    for n, session in enumerate(plan.sessions, 1):
        progress(n, total, session)
        confirmed, retried = _session(session, start)
        if not confirmed:
            result.stopped_early = True
            result.reason = (f"Hindsight could not confirm session {session.session_id}. "
                             "It was left unmarked. Check the bank before retrying.")
            break
        mark_done(session)
        result.done.append(session)
        result.confirmed.append(session)
        result.sessions_done += 1
        result.turns_sent += len(session.turns)
        if retried and n < total:
            result.stopped_early = True
            result.reason = "Hindsight finished the retry during shutdown. Run Backfill again to resume."
            break
    return result
