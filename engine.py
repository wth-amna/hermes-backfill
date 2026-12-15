"""Backfill engine: replay past Hermes sessions into the active memory provider.

Everything here works on plain data so it can be tested without a running agent.
Hermes modules are imported inside functions so the plugin loads fast and a missing
or renamed internal shows up as a clear error instead of a broken plugin.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

# Sources that are not the user's own conversations. Cron runs and subagents are
# skipped by default; the user can opt back in with --include-source.
DEFAULT_SKIP_SOURCES = ("cron", "subagent", "delegate", "batch")

# Providers known to make an LLM call per replayed turn (cost warning in the dry run).
LLM_BACKED_PROVIDERS = {"mem0", "hindsight", "honcho", "supermemory", "retaindb", "byterover", "openviking"}

# Providers that do not learn from conversation turns, so replaying history adds little (dry-run note).
NOTES_ONLY_PROVIDERS = {
    "birkin-mnemosyne": "keeps notes the agent writes on purpose, plus an opt-in handoff that stores only the last "
                        "user and assistant message of each session. Replaying old sessions adds at most that "
                        "last exchange, so recall of your history will stay low.",
}

STATE_KEY_PREFIX = "imported:"  # one PluginState key per provider: imported:<provider>
CHECK_KEY_PREFIX = "check:"     # last recall-check result per provider
LIVE_KEY_PREFIX = "live_since:" # when the first import into a provider started
TURNS_KEY_PREFIX = "turns:"     # fingerprints of the turns sent to a provider (16 hex chars each, no text)


class BackfillError(Exception):
    """A problem the user can fix (no provider, provider missing, gateway running)."""


@dataclass
class Turn:
    user: str
    assistant: str
    messages: list[dict[str, Any]]  # conversation up to and including this turn


@dataclass
class SessionPlan:
    session_id: str
    source: str
    started_at: float
    turns: list[Turn]
    messages: list[dict[str, Any]]
    ids: list[str] = field(default_factory=list)  # every session of a compressed conversation, root first
    parent_session_id: str = field(default="", kw_only=True, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not self.ids:
            self.ids = [self.session_id]


@dataclass
class Plan:
    provider: str
    sessions: list[SessionPlan] = field(default_factory=list)
    skipped_imported: int = 0
    skipped_source: int = 0
    skipped_empty: int = 0
    skipped_live: int = 0  # started after the first import, so the provider already saw them live
    skipped_copies: int = 0  # turns already sent: a /branch copy, or a turn imported before

    @property
    def turn_count(self) -> int:
        return sum(len(s.turns) for s in self.sessions)


# ── reading history ──────────────────────────────────────────────────────────

def _text(content: Any) -> str:
    """Plain text of a message content (string, or a list of content parts)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text")]
        return "\n".join(x for x in parts if x).strip()
    return ""


def _is_summary(message: dict[str, Any]) -> bool:
    """A context-compaction handoff summary is not something the user said."""
    try:
        from agent.context_compressor import is_compaction_summary_message
        return bool(is_compaction_summary_message(message))
    except Exception:  # noqa: BLE001 - older/newer Hermes: fall back to "not a summary"
        return False


def pair_turns(messages: list[dict[str, Any]]) -> list[Turn]:
    """Pair each user message with the assistant's final text reply before the next user message.

    Tool calls and tool results in between are kept in ``messages`` (providers may read them) but
    the turn text is the user's words and the assistant's last visible answer, which is what a live
    chat hands to ``sync_turn``.
    """
    turns: list[Turn] = []
    pending_user: Optional[str] = None
    pending_reply = ""
    for i, msg in enumerate(messages):
        role = msg.get("role")
        if role == "user":
            if pending_user is not None and pending_reply:
                turns.append(Turn(pending_user, pending_reply, messages[:i]))
            text = _text(msg.get("content"))
            pending_user = text if text and not _is_summary(msg) else None
            pending_reply = ""
        elif role == "assistant" and pending_user is not None:
            text = _text(msg.get("content"))
            if text:
                pending_reply = text
    if pending_user is not None and pending_reply:
        turns.append(Turn(pending_user, pending_reply, list(messages)))
    return turns


def turn_key(turn: Turn) -> str:
    """Short fingerprint of a turn's text, to send each exchange once (the text itself is never stored)."""
    import hashlib
    return hashlib.sha256(f"{turn.user}\x00{turn.assistant}".encode("utf-8")).hexdigest()[:16]


def _compression_chains(db: Any, rows: list[dict[str, Any]]) -> tuple[dict[str, list[str]], set[str]]:
    """{root id: [root, ..., tip]} for conversations Hermes compressed into several sessions, and the ids of
    every non-root segment. A segment repeats the end of its parent (Hermes copies the recent turns into the
    continuation), so the whole chain is read once, through Hermes's own de-duplicated lineage view."""
    chains: dict[str, list[str]] = {}
    covered: set[str] = set()
    for row in rows:
        if row.get("end_reason") != "compression":
            continue
        try:
            chain = list(db.get_compression_chain(row["id"]))
        except Exception:  # noqa: BLE001 - older Hermes: treat the session on its own
            chain = [row["id"]]
        if len(chain) > 1:
            chains[row["id"]] = chain
            covered.update(chain[1:])
    return {root: chain for root, chain in chains.items() if root not in covered}, covered


def build_plan(db: Any, provider: str, imported: Iterable[str], *, since: Optional[float] = None,
               until: Optional[float] = None, limit: Optional[int] = None,
               include_sources: Iterable[str] = (), live_since: Optional[float] = None,
               sent_turns: Iterable[str] = (), only_session: Optional[str] = None) -> Plan:
    """Choose the conversations to import, oldest first.

    ``live_since`` is when the first import into this provider started. Sessions that began after it ran with
    the provider active, so it already received their turns live; they are skipped, not sent twice.
    ``sent_turns`` holds the fingerprints of turns sent before; a turn seen again (an explicit /branch copies
    its parent's transcript) is not sent again. ``only_session`` selects one root before turn deduplication,
    so an unrelated copy cannot hide an exchange when reconstructing an interrupted import.
    """
    plan = Plan(provider=provider)
    done = set(imported)
    seen = set(sent_turns)
    skip_sources = set(DEFAULT_SKIP_SOURCES) - set(include_sources)
    rows = db.list_sessions_rich(limit=1_000_000, include_children=True, include_archived=True,
                                 project_compression_tips=False)
    rows = sorted(rows, key=lambda r: r.get("started_at") or 0)
    chains, covered = _compression_chains(db, rows)
    for row in rows:
        sid, source, started = row["id"], (row.get("source") or ""), float(row.get("started_at") or 0)
        if sid in covered:  # a later segment of a compressed conversation: read with its root
            continue
        if only_session is not None and sid != only_session:
            continue
        chain = chains.get(sid, [sid])
        if since is not None and started < since:
            continue
        if until is not None and started >= until:
            continue
        if any(i in done for i in chain):
            plan.skipped_imported += 1
            continue
        if live_since is not None and started >= live_since:
            plan.skipped_live += 1
            continue
        if source in skip_sources:
            plan.skipped_source += 1
            continue
        if len(chain) > 1:
            messages = db.get_messages_as_conversation(chain[-1], include_ancestors=True, include_compacted=True)
        else:
            messages = db.get_messages_as_conversation(sid, include_compacted=True)
        turns = []
        for turn in pair_turns(messages):
            key = turn_key(turn)
            if key in seen:
                plan.skipped_copies += 1
                continue
            seen.add(key)
            turns.append(turn)
        if not turns:
            plan.skipped_empty += 1
            continue
        plan.sessions.append(SessionPlan(sid, source, started, turns, messages, ids=chain,
                                         parent_session_id=row.get("parent_session_id") or ""))
        if limit is not None and len(plan.sessions) >= limit:
            break
    return plan


# ── the provider ─────────────────────────────────────────────────────────────

def active_provider_name() -> str:
    from hermes_cli.config import load_config
    memory = load_config().get("memory") or {}
    name = (memory.get("provider") or "").strip() if isinstance(memory, dict) else ""
    if not name or name == "builtin":
        raise BackfillError("No external memory provider is active. Set one first, for example "
                            "`hermes memory setup holographic`, then run Backfill.")
    return name


def gateway_pid() -> Optional[int]:
    """PID of a running gateway for this profile, or None (never cleans up pid files)."""
    try:
        from gateway.status import get_running_pid
        return get_running_pid(cleanup_stale=False)
    except Exception:  # noqa: BLE001
        return None


def open_manager(provider_name: str, session_id: str) -> Any:
    """Load the provider by name and bind it to this profile through Hermes's MemoryManager."""
    from agent.memory_manager import MemoryManager
    from hermes_constants import get_hermes_home
    from plugins.memory import load_memory_provider  # not on the public plugin API list (validate warns)

    provider = load_memory_provider(provider_name)
    if provider is None:
        raise BackfillError(f"Memory provider '{provider_name}' is configured but could not be loaded. "
                            f"Check `hermes plugins list` and `hermes memory status`.")
    if not provider.is_available():
        reason = ""
        try:
            reason = provider.unavailable_reason()
        except Exception:  # noqa: BLE001
            pass
        raise BackfillError(f"Memory provider '{provider_name}' is not ready{': ' + reason if reason else ''}.")
    manager = MemoryManager()
    manager.add_provider(provider)
    if not any(p.name == provider_name for p in manager.providers):
        raise BackfillError(f"Hermes refused to register provider '{provider_name}'. See agent.log.")
    # agent_context="primary": providers skip writes for cron/subagent/flush contexts.
    kwargs = dict(platform="cli", hermes_home=str(get_hermes_home()), agent_context="primary")
    if provider_name == "hindsight" and session_id == "backfill":
        from . import hindsight_support
        try:
            hindsight_support.initialize(manager, provider, session_id, **kwargs)
        except BaseException:
            manager.shutdown_all()
            raise
    else:
        manager.initialize_all(session_id, **kwargs)
    return manager


@contextmanager
def import_manager(provider: str):
    """Own one import manager through shutdown, including failures while writing a checkpoint."""
    with ProviderWarnings(provider) as warnings:
        manager = open_manager(provider, session_id="backfill")
        try:
            yield manager, warnings
        finally:
            start = len(warnings.records)
            manager.shutdown_all()
            warnings.shutdown = warnings.since(start)


# ── provider problems ────────────────────────────────────────────────────────

import re as _re

# Warnings that announce the provider's own retry ("retain failed (attempt 1), will resend it with the next
# retain") are not losses: the drain wait below covers the retry.
RETRY_PATTERN = _re.compile(r"will (resend|retry)|retrying|\bwill be retried\b", _re.IGNORECASE)

class ProviderWarnings:
    """Collects WARNING+ log records from Hermes's memory manager and the provider while an import runs.

    MemoryManager swallows provider exceptions (it only logs them), and some providers write through their own
    background queue and drop what is left at shutdown with a warning ("abandoning 17 pending retain(s)"). A
    write that silently failed must not be recorded as imported, so the import checks this between sessions and
    after shutdown.
    """

    def __init__(self, provider_name: str):
        import logging
        self.records: list[str] = []
        self.shutdown: list[str] = []
        key = provider_name.lower().replace("-", "_")
        watcher = self

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                name = record.name.lower().replace("-", "_")
                if name == "agent.memory_manager" or key in name:
                    try:
                        message = record.getMessage()
                    except Exception:  # noqa: BLE001
                        message = str(record.msg)
                    if not RETRY_PATTERN.search(message):  # the provider retries it itself: not a loss
                        watcher.records.append(message)

        self._handler = _Handler(level=logging.WARNING)
        self._logging = logging

    def __enter__(self) -> "ProviderWarnings":
        self._logging.getLogger().addHandler(self._handler)
        return self

    def __exit__(self, *exc: Any) -> None:
        self._logging.getLogger().removeHandler(self._handler)

    def since(self, mark: int) -> list[str]:
        return self.records[mark:]


# Methods some providers expose to wait for writes queued in their own background writer (MemoryManager's
# flush_pending only covers Hermes's queue). Looked up by name and called only if present.
PROVIDER_DRAIN_METHODS = ("wait_for_pending_writes", "_wait_for_retains_drained")  # the latter: Hindsight


def provider_drain(manager: Any) -> Optional[Callable[[float], bool]]:
    """A callable that blocks until the provider's own write queue is empty (True) or the timeout passes (False),
    or None when the provider has no such method."""
    for provider in getattr(manager, "providers", None) or []:
        for name in PROVIDER_DRAIN_METHODS:
            method = getattr(provider, name, None)
            if callable(method):
                return lambda timeout, _m=method: bool(_m(timeout))
    return None


# ── import ───────────────────────────────────────────────────────────────────

@dataclass
class ImportResult:
    sessions_done: int = 0
    turns_sent: int = 0
    stopped_early: bool = False
    reason: str = ""
    done: list[SessionPlan] = field(default_factory=list)  # marked imported in this run
    confirmed: list[SessionPlan] = field(default_factory=list)  # ...whose writes the provider confirmed stored

    @property
    def unconfirmed(self) -> list[SessionPlan]:
        ok = {id(s) for s in self.confirmed}
        return [s for s in self.done if id(s) not in ok]


def run_import(plan: Plan, manager: Any, mark_done: Callable[[SessionPlan], None], *,
               flush_timeout: float = 300.0, progress: Callable[[int, int, SessionPlan], None] = lambda *a: None,
               warnings: Optional["ProviderWarnings"] = None) -> ImportResult:
    """Replay each planned session, then mark it imported only after its writes are flushed and the provider
    reported no problem while handling it."""
    result = ImportResult()
    total = len(plan.sessions)
    drain = provider_drain(manager)
    try:
        for n, session in enumerate(plan.sessions, 1):
            mark = len(warnings.records) if warnings else 0
            progress(n, total, session)
            # tell providers a new conversation starts, so what they store is filed under the original session
            # (provenance), and per-session buffers start empty; older Hermes without the hook just skips it
            switch = getattr(manager, "on_session_switch", None)
            if callable(switch):
                switch(session.session_id, reset=True)
            for turn in session.turns:
                manager.sync_all(turn.user, turn.assistant, session_id=session.session_id, messages=turn.messages)
                result.turns_sent += 1
            manager.on_session_end(session.messages)
            if not manager.flush_pending(flush_timeout):
                result.stopped_early = True
                result.reason = (f"the provider did not finish writing session {session.session_id} within "
                                 f"{int(flush_timeout)}s; it was not marked as imported")
                break
            # providers that extract with an LLM can need a minute per turn on a local model
            budget = max(flush_timeout, 120.0 * len(session.turns))
            if drain is not None and not drain(budget):
                result.stopped_early = True
                result.reason = (f"the provider was still processing session {session.session_id} after "
                                 f"{int(budget)}s; it was not marked as imported. Run Backfill again to continue.")
                break
            problems = warnings.since(mark) if warnings else []
            if problems:
                result.stopped_early = True
                result.reason = (f"the provider reported a problem while storing session {session.session_id}, so "
                                 f"it was not marked as imported: {problems[0][:300]}")
                break
            mark_done(session)
            result.done.append(session)
            if drain is not None:  # the provider confirmed this session's writes: a later drop cannot touch it
                result.confirmed.append(session)
            result.sessions_done += 1
    except KeyboardInterrupt:
        manager.flush_pending(30)
        result.stopped_early = True
        result.reason = "interrupted; finished sessions are saved and the next run continues from there"
    return result


# ── recall check ─────────────────────────────────────────────────────────────

@dataclass
class CheckItem:
    question: str
    answer: str
    hit: bool = False
    recalled: str = ""


def score_recall(manager: Any, items: list[CheckItem], session_id: str = "backfill-check") -> int:
    """Ask the provider to recall each question; a hit means the answer text comes back.

    Each question gets its own session id: providers such as Holographic do not repeat a fact they already
    injected in the same session, so sharing one id would score later questions as misses.
    """
    hits = 0
    for n, item in enumerate(items, 1):
        item.recalled = manager.prefetch_all(item.question, session_id=f"{session_id}-{n}") or ""
        item.hit = item.answer.lower() in item.recalled.lower()
        hits += item.hit
    return hits


QUESTION_PROMPT = (
    "Below are numbered excerpts of past conversations between a user and an assistant. For EACH excerpt, write "
    "one short question about the user that the excerpt answers (a preference, habit, decision, tool or name). "
    "Word the question the way the user might ask it months later, in your own words: do not reuse the user's "
    "distinctive words. The answer must be 1 to 3 words copied exactly from the user's own message. Reply with "
    "one line per excerpt, nothing else:\n"
    "<number>. Q: <question> | A: <answer>\n"
    "If an excerpt states nothing durable about the user, write <number>. NONE"
)

QUESTIONS_PER_CALL = 5  # one call per few sessions: a local "thinking" model thinks once per call, not per question


def _excerpt(session: SessionPlan) -> str:
    return "\n".join(f"User: {t.user}\nAssistant: {t.assistant}" for t in session.turns[:6])[:2000]


def parse_numbered(reply: str) -> dict[int, tuple[str, str]]:
    """``3. Q: question | A: answer`` lines -> {3: (question, answer)}; other lines are ignored."""
    import re
    found: dict[int, tuple[str, str]] = {}
    for line in (reply or "").splitlines():
        m = re.match(r"\s*\**(\d+)[.)]\**\s*Q:\s*(.+?)\s*\|\s*A:\s*(.+?)\s*$", line)
        if m:
            found[int(m.group(1))] = (m.group(2).strip(), m.group(3).strip().strip(".\"'*"))
    return found


def generate_items(llm: Any, plan_sessions: list[SessionPlan], count: int,
                   task: Optional[str] = None) -> list[CheckItem]:
    """Use the user's Hermes model to write one question per sampled session, a few sessions per call."""
    import random
    sample = random.Random(7).sample(plan_sessions, min(count, len(plan_sessions)))
    items: list[CheckItem] = []
    errors: list[str] = []
    for start in range(0, len(sample), QUESTIONS_PER_CALL):
        group = [_excerpt(s) for s in sample[start:start + QUESTIONS_PER_CALL]]
        prompt = "\n\n".join(f"Excerpt {n}:\n{text}" for n, text in enumerate(group, 1))
        try:
            # generous timeout: local "thinking" models can spend a minute or two before answering
            reply = llm.complete([{"role": "system", "content": QUESTION_PROMPT},
                                  {"role": "user", "content": prompt}],
                                 max_tokens=80 * len(group), temperature=0, timeout=240,
                                 purpose="backfill recall check", task=task).text
        except Exception as exc:  # noqa: BLE001 - one failed call skips its sessions, not the whole check
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        for n, (q, a) in sorted(parse_numbered(reply).items()):
            # keep only answers the user really said in that excerpt: the model cannot invent the key
            if 1 <= n <= len(group) and q and a and a.lower() in group[n - 1].lower():
                items.append(CheckItem(q, a))
    if not items and errors:
        raise BackfillError(f"Your Hermes model could not write questions ({errors[0]}). "
                            f"Pass your own with --questions FILE instead.")
    return items


def now() -> float:
    return time.time()
