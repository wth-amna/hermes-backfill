"""The private Hermes and Hindsight hooks used by bounded imports only."""
from __future__ import annotations

from typing import Any

from .engine import BackfillError
from .hindsight_checkpoint import digest


class Adapter:
    def __init__(self, provider: Any):
        if (getattr(provider, "_mode", None) not in ("local_external", "cloud")
                or getattr(provider, "_retain_async", None) is not False
                or getattr(provider, "_auto_retain", None) is not True
                or getattr(provider, "_bank_source", None) != "bank_id"
                or not getattr(provider, "_bank_id", None)
                or not all(hasattr(provider, name) for name in (
                    "_api_url", "_retain_source", "_retain_context", "_retain_tags",
                    "_observation_scopes", "_retain_strategy"))
                or getattr(provider, "_write_bank_ids", None) != [provider._bank_id]
                or not all(callable(getattr(provider, name, None)) for name in (
                    "_build_turn_messages", "_build_metadata", "_build_retain_kwargs", "_retain_batch"))):
            raise BackfillError("Chunked replay requires a compatible Hindsight provider, one fixed external bank, "
                                "auto_retain enabled and retain_async false.")
        self.provider = provider

    @classmethod
    def preview(cls) -> Adapter:
        """Read settings without initializing a manager, SDK client or daemon."""
        try:
            from plugins.memory import import_provider_module
            mod = import_provider_module("hindsight")
            cfg = mod._load_config()
            provider = mod.HindsightMemoryProvider()
            provider._mode = cfg.get("mode", "cloud")
            provider._apply_connection_settings(cfg)
            provider._apply_retain_settings(cfg)
            return cls(provider)
        except BackfillError:
            raise
        except Exception:
            raise BackfillError("Cannot load settings for bounded Hindsight replay.") from None

    @classmethod
    def live(cls, manager: Any) -> Adapter:
        return cls(next((p for p in manager.providers if p.name == "hindsight"), None))

    def scope(self) -> list:
        """Keep the v1 identity field order. Exclude credentials and the changing audit clock."""
        from hermes_constants import get_hermes_home
        p = self.provider
        return ["backfill-v1", str(get_hermes_home().resolve()), p._api_url, p._bank_id,
                p._retain_source, p._retain_context, p._retain_tags, p._observation_scopes, p._retain_strategy]

    def messages(self, turn) -> list[dict]:
        # A secret can span parts or be identified only in a tool result. Apply
        # the manager's transcript-aware redaction before partitioning.
        try:
            from agent.memory_manager import MemoryManager, _redact_for_provider
            user = MemoryManager._strip_skill_scaffolding(turn.user)
            if not user:
                raise BackfillError("Hermes excluded a user turn. No Hindsight checkpoint was advanced.")
            user, answer, _ = _redact_for_provider(user, turn.assistant, turn.messages)
            messages = self.provider._build_turn_messages(user, answer)
            if [m.get("role") for m in messages] != ["user", "assistant"]:
                raise BackfillError("Unsupported Hindsight message layout.")
            return messages
        except BackfillError:
            raise
        except Exception:
            raise BackfillError("Cannot prepare redacted Hindsight messages.") from None

    def prepare(self, session, part, ordinal: int, total: int) -> dict:
        """Build and validate locally before recording an in-flight write."""
        try:
            p = self.provider
            metadata = p._build_metadata(message_count=part.messages, turn_index=part.turn)
            metadata.update(session_id=session.session_id, platform=session.source, backfill_part=str(ordinal),
                            backfill_parts=str(total), backfill_sha256=digest(part.content))
            tags = [f"session:{session.session_id}"]
            if session.parent_session_id and session.parent_session_id != session.session_id:
                tags.append(f"parent:{session.parent_session_id}")
            item = p._build_retain_kwargs(part.content, metadata=metadata, context=p._retain_context,
                                          tags=tags, occurred_at=part.timestamp)
            if (item.get("content") != part.content or item.get("document_id") or item.get("update_mode")
                    or item.get("metadata") != metadata or item.get("timestamp") != part.timestamp
                    or not set(tags).issubset(item.get("tags", []))):
                raise BackfillError("Unexpected Hindsight item encoding.")
            return item
        except Exception:
            raise BackfillError("Could not prepare this Hindsight part. No request sent for it.") from None

    def send(self, item: dict, doc: str) -> None:
        p = self.provider
        response = p._retain_batch(item, bank_id=p._bank_id, document_id=doc, retain_async=False)
        if not (response.success is True and response.bank_id == p._bank_id
                and response.items_count == 1 and response.var_async is False
                and not response.operation_id and not response.operation_ids):
            raise BackfillError("Unexpected Hindsight acknowledgement.")
