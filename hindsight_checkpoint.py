"""Profile-local progress for bounded replay. No provider calls or terminal output."""
from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from .engine import BackfillError, SessionPlan, turn_key

KEY = "pending:hindsight"


@contextmanager
def lock(state: Any) -> Iterator[None]:
    """Serialize all Hindsight writers, including ordinary planning and manual resolution."""
    directory = getattr(state, "data_dir", None)
    if directory is None:
        from hermes_constants import get_hermes_home
        directory = get_hermes_home() / "plugin-data" / "backfill"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".hindsight-import.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BackfillError("Cannot acquire the Hindsight import lock. Check for another import.") from exc
        yield  # Closing the descriptor releases the OS lock even on interruption.


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def document(plan: str, index: int) -> str:
    return "backfill-" + digest(f"{plan}:{index}")


def _hex(value: str, length: int = 64) -> bool:
    return isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value) is not None


def read(state: Any) -> dict | None:
    record = state.get(KEY)
    if record is None:
        return None
    try:
        n, total, ceiling = record["confirmed"], record["total"], record["ceiling"]
        pending = record["pending"]
        if (all(type(i) is int for i in (n, total, ceiling)) and 0 <= n <= total and total > 0 and ceiling > 0
                and _hex(record["plan"]) and ("destination" not in record or _hex(record["destination"]))
                and isinstance(record["ids"], list) and record["ids"]
                and all(isinstance(s, str) and s for s in record["ids"])
                and isinstance(record["keys"], list) and record["keys"] and all(_hex(k, 16) for k in record["keys"])
                and (pending is None or (n < total and pending == document(record["plan"], n)
                                        and _hex(record["sha256"])))):
            return record
    except (TypeError, KeyError):
        pass
    raise BackfillError("Invalid Hindsight checkpoint. Restore the saved plugin state before resuming.")


def describe(record: dict) -> str:
    text = f"Hindsight progress: {record['confirmed']}/{record['total']} parts confirmed"
    if record["pending"]:
        text += (f"\nUnconfirmed document: {record['pending']}\nContent SHA-256: {record['sha256']}"
                 "\nCheck the document in the bank before using 'backfill resolve-hindsight'.")
    elif record["confirmed"] == record["total"]:
        text += "\nAll parts confirmed. A checkpoint update is pending."
    return text


def check_selection(record: dict, ceiling: int | None, dry_run: bool) -> None:
    if ceiling != record["ceiling"]:
        raise BackfillError(describe(record) + f"\nResume with --hindsight-chunk-chars {record['ceiling']}.")
    if record["pending"] and not dry_run:
        raise BackfillError(describe(record))


def resolve(state: Any, record: dict, stored: bool) -> None:
    if not record["pending"]:
        raise BackfillError("No unresolved Hindsight write.")
    state.set(KEY, {**record, "confirmed": record["confirmed"] + int(stored), "pending": None})


def repair(state: Any, record: dict, mark_keys) -> None:
    """Idempotent even if only the first of the two ordinary ledger writes succeeded."""
    if record["pending"] or record["confirmed"] != record["total"]:
        raise BackfillError(describe(record))
    mark_keys(record["ids"], record["keys"])
    state.set(KEY, None)


class Progress:
    """Keep uncertainty across process exits. Persist only identifiers, hashes and counters."""
    def __init__(self, state: Any, session: SessionPlan, plan: str, destination: str, ceiling: int, total: int):
        self.session = session
        self.state = state
        fields = dict(plan=plan, ids=session.ids, keys=[turn_key(turn) for turn in session.turns],
                      ceiling=ceiling, total=total, destination=destination)
        current = read(state) or dict(confirmed=0, pending=None, **fields)
        # Older checkpoints have no separate destination hash. Their plan already binds the destination.
        current = {"destination": destination, **current}
        if current["pending"] or any(current[k] != value for k, value in fields.items()):
            raise BackfillError("Unfinished Hindsight session. Resume the original plan and destination.")
        self.record = current

    def begin(self, content: str) -> str:
        if self.record["pending"] or self.record["confirmed"] >= self.record["total"]:
            raise BackfillError(describe(self.record))
        doc = document(self.record["plan"], self.record["confirmed"])
        self.record = {**self.record, "pending": doc, "sha256": digest(content)}
        self.state.set(KEY, self.record)
        return doc

    def confirm(self) -> None:
        if not self.record["pending"]:
            raise BackfillError("No Hindsight request awaiting confirmation.")
        self.record = {**self.record, "pending": None, "confirmed": self.record["confirmed"] + 1}
        self.state.set(KEY, self.record)

    def finish(self, mark_done: Callable[[SessionPlan], None]) -> None:
        if self.record["pending"] or self.record["confirmed"] != self.record["total"]:
            raise BackfillError(describe(self.record))
        mark_done(self.session)
        self.state.set(KEY, None)
