"""Checks shared by Hindsight imports. No provider import or client setup at module load."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Iterator

from .engine import BackfillError


@contextmanager
def observe(instance: Any, name: str, received: Callable[..., None]) -> Iterator[None]:
    """Observe a return value on the CLI's own instance. Leave the class and other instances alone."""
    original = getattr(instance, name, None)
    if not callable(original):
        raise BackfillError(f"Hindsight does not expose {name}. Cannot verify this import.")
    missing = object()
    previous = vars(instance).get(name, missing)

    def checked(*args, **kwargs):
        result = original(*args, **kwargs)
        received(result, *args, **kwargs)
        return result

    setattr(instance, name, checked)
    try:
        yield
    finally:
        if previous is missing:
            delattr(instance, name)
        else:
            setattr(instance, name, previous)


def initialize(manager: Any, provider: Any, session_id: str, **kwargs: Any) -> None:
    """MemoryManager logs and swallows initialization failures, even on a partially configured instance."""
    initialized = False

    def ready(*args, **kwargs):
        nonlocal initialized
        initialized = True

    with observe(provider, "initialize", ready):
        manager.initialize_all(session_id, **kwargs)
    if not initialized or not any(p is provider for p in manager.providers):
        raise BackfillError("Hindsight initialization failed. Check the provider configuration.")
    if (not callable(getattr(manager, "_owner_allows", None))
            or not callable(getattr(manager, "_fork_turn_hooks_suppressed", None))
            or manager._fork_turn_hooks_suppressed() or not manager._owner_allows("sync_turn")):
        raise BackfillError("Hermes did not authorize this profile to sync turns.")
    if getattr(provider, "_auto_retain", None) is not True:
        raise BackfillError("Hindsight requires auto_retain enabled for this import.")
