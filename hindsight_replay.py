"""Opt-in, single-item synchronous Hindsight replay.

The ceiling is an operator-supplied character limit on MemoryItem.content.
Never enqueue these parts through sync_turn. That path can resend the session
prefix on switch and retry ambiguous synchronous writes during shutdown.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterator

from . import engine, hindsight_checkpoint as checkpoint
from .hindsight_adapter import Adapter
from .hindsight_checkpoint import digest
from .engine import BackfillError


def _encode(messages):
    return json.dumps(messages, ensure_ascii=False)


def split(messages, ceiling):
    """Keep the turn whole when possible. Only split content, never the serialized JSON."""
    if not messages or type(ceiling) is not int or ceiling < 1:
        raise BackfillError("Provide a positive --hindsight-chunk-chars limit.")
    for msg in messages:
        text = msg["content"]
        if not isinstance(text, str) or not text:
            raise BackfillError("Expected nonempty Hindsight text messages.")
        if ("⟦hs-att:" in text or any((ord(c) < 32 and c not in "\t\n\r") or ord(c) == 127
                                      or 0xD800 <= ord(c) <= 0xDFFF for c in text)):
            raise BackfillError("Chunked Hindsight import requires plain text without attachment markers or unsafe characters.")
    if len(_encode(messages)) <= ceiling:
        yield messages
        return
    for msg in messages:
        text = msg["content"]
        room = ceiling - len(_encode([{**msg, "content": ""}]))
        start = 0
        while start < len(text):
            lo, hi = start, min(len(text), start + room)
            # Quotes, backslashes and newlines expand in the inner JSON array.
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(_encode([{**msg, "content": text[start:mid]}])) <= ceiling:
                    lo = mid
                else:
                    hi = mid - 1
            if lo == start:
                raise BackfillError("--hindsight-chunk-chars is too small for a message and its timestamp.")
            if lo < len(text):
                for separator in ("\n\n", "\n", ". ", " "):
                    cut = text.rfind(separator, start + (lo - start) // 2, lo)
                    if cut >= start:
                        lo = cut + len(separator)
                        break
            yield [{**msg, "content": text[start:lo]}]
            start = lo


def _when(turn, role, fallback):
    # pair_turns takes the last nonempty answer following the latest user.
    for msg in reversed(turn.messages):
        if msg.get("role") == role and engine._text(msg.get("content")):
            value = msg.get("timestamp")
            if isinstance(value, (int, float)):
                fallback = value
            break
    try:
        return datetime.fromtimestamp(fallback, timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError, TypeError) as exc:
        raise BackfillError("Invalid Hindsight source timestamp.") from exc


@dataclass(frozen=True)
class Part:
    turn: int
    content: str
    messages: int
    timestamp: str


def _parts(adapter: Adapter, session: engine.SessionPlan, ceiling: int) -> Iterator[Part]:
    for index, turn in enumerate(session.turns, 1):
        messages = adapter.messages(turn)
        for message in messages:
            message["timestamp"] = _when(turn, message["role"], session.started_at)
        for group in split(messages, ceiling):
            yield Part(index, _encode(group), len(group), group[0]["timestamp"])


def _manifest(adapter: Adapter, session: engine.SessionPlan, ceiling: int, parts: list[Part]) -> str:
    # Keep the original byte representation so existing checkpoints and document IDs still work.
    scope = adapter.scope() + [session.ids, session.source, session.parent_session_id, ceiling,
                               [engine.turn_key(t) for t in session.turns]]
    return digest(_encode([scope, [[p.turn, digest(p.content)] for p in parts]]))


def _verify_destination(record: dict, state, session_db) -> None:
    """Repair and resolution can bypass planning, so verify their destination independently."""
    adapter = Adapter.preview()
    if "destination" in record:
        if record["destination"] == digest(_encode(adapter.scope())):
            return
    else:
        # Legacy state binds the destination only in the manifest. Rebuild this
        # root alone, ignoring any of its own partially saved session/turn keys.
        sent = set(state.get(engine.TURNS_KEY_PREFIX + "hindsight") or ()) - set(record["keys"])
        plan = engine.build_plan(session_db(), "hindsight", (), sent_turns=sent,
                                 include_sources=engine.DEFAULT_SKIP_SOURCES, only_session=record["ids"][0])
        if plan.sessions and plan.sessions[0].ids == record["ids"]:
            session = plan.sessions[0]
            parts = list(_parts(adapter, session, record["ceiling"]))
            if (_manifest(adapter, session, record["ceiling"], parts) == record["plan"]
                    and [engine.turn_key(t) for t in session.turns] == record["keys"]
                    and len(parts) == record["total"]):
                return
    raise BackfillError("Hindsight checkpoint mismatch. Restore the original profile, bank and settings.")


def preflight(record: dict, state, ceiling: int | None, dry_run: bool, session_db, mark_keys) -> str | None:
    if record["confirmed"] == record["total"]:
        _verify_destination(record, state, session_db)
        if dry_run:
            return checkpoint.describe(record) + " Dry run: nothing was sent."
        checkpoint.repair(state, record, mark_keys)
        return "Completed the interrupted Hindsight checkpoint. No new requests sent."
    checkpoint.check_selection(record, ceiling, dry_run)
    return None


def resolve(state, doc: str, stored: bool, session_db) -> None:
    with checkpoint.lock(state):
        record = checkpoint.read(state)
        if not record or not doc or record["pending"] != doc:
            raise BackfillError("Document ID does not match the unresolved Hindsight write.")
        _verify_destination(record, state, session_db)
        checkpoint.resolve(state, record, stored)


@dataclass(frozen=True)
class Preview:
    manifests: tuple[str, ...]
    requests: int


def preview(plan: engine.Plan, ceiling: int, record: dict | None) -> Preview:
    """Discard serialized content after each session."""
    if not plan.sessions and not record:
        return Preview((), 0)
    adapter = Adapter.preview()
    manifests = []
    requests = 0
    for session in plan.sessions:
        parts = list(_parts(adapter, session, ceiling))
        manifests.append(_manifest(adapter, session, ceiling, parts))
        requests += len(parts)
    if record:
        if not manifests or manifests[0] != record["plan"]:
            raise BackfillError("Unfinished Hindsight session. Resume with the original selection, bank and chunk limit.")
        requests -= record["confirmed"]
    return Preview(tuple(manifests), requests)


def run(manager, plan: engine.Plan, ceiling: int, expected: Preview, state, start: Callable[[], None],
        mark_done: Callable[[engine.SessionPlan], None], progress: Callable[[int, int, int], None]) -> None:
    adapter = Adapter.live(manager)
    for n, (session, manifest) in enumerate(zip(plan.sessions, expected.manifests, strict=True), 1):
        parts = list(_parts(adapter, session, ceiling))
        if _manifest(adapter, session, ceiling, parts) != manifest:
            raise BackfillError("Hindsight destination or content changed after preview.")
        journal = checkpoint.Progress(state, session, manifest, digest(_encode(adapter.scope())), ceiling, len(parts))
        first = journal.record["confirmed"]
        for i in range(first, len(parts)):
            part = parts[i]
            item = adapter.prepare(session, part, i + 1, len(parts))
            progress(n, i + 1, len(parts))
            if n == 1 and i == first:
                start()
            doc = journal.begin(part.content)
            try:
                adapter.send(item, doc)
            except Exception as exc:
                # The response may contain credentials or a copy of the request.
                raise BackfillError(f"Hindsight write not confirmed ({type(exc).__name__}).\n"
                                    + checkpoint.describe(journal.record)) from None
            journal.confirm()
        journal.finish(mark_done)
