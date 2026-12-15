"""Exercise the real Hermes manager and Hindsight writer with no service or LLM.

Run with a Hermes interpreter that has Hindsight's client installed:
    python -I -B tests/run_hindsight.py /path/to/hermes-agent /path/to/hindsight
"""
import argparse
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class State(dict):
    set = dict.__setitem__


class Rejected(Exception):
    status = 403


def exercise(home):
    import backfill
    from hermes_state import SessionDB
    from plugins.memory import import_provider_module

    db = SessionDB()
    db.create_session("sample", "matrix")
    db.append_message("sample", "user", "I prefer tea.")
    db.append_message("sample", "assistant", "Noted.")
    db.end_session("sample", "user_exit")
    db.close()
    history = home / "state.db"
    before = hashlib.sha256(history.read_bytes()).digest()

    module = import_provider_module("hindsight")
    parser = argparse.ArgumentParser()
    backfill._setup_cli(parser)
    from agent.memory_manager import MemoryManager
    from hindsight_client_api.api.memory_api import MemoryApi
    from hindsight_client_api.api.operations_api import OperationsApi
    from hindsight_client_api.exceptions import NotFoundException
    from hindsight_client_api.models.retain_response import RetainResponse

    class AppendRefused(Exception):
        status = 400
        body = "document text storage"

    def check(label, actions, *, version="1.0.0", settings=None, expected=0, saved=1,
              quiet=False, denied=False, status="completed", limit=1, expected_order=None, turns=None):
        config = dict(mode="local_external", api_url="https://example.invalid", bank_id="fixture",
                      retain_async=False)
        config.update(settings or {})
        (home / "hindsight/config.json").write_text(json.dumps(config), encoding="utf-8")
        events = []

        class Trace(State):
            def set(self, key, value):
                if key == "imported:hindsight":
                    events.append("mark " + value[-1])
                self[key] = value

        state = Trace()
        backfill._CTX = SimpleNamespace(state=state)
        pending = list(actions)
        statuses = []

        async def retain(api, bank_id, request, **kwargs):
            assert len(request.items) == 1
            item = request.items[0]
            events.append("send " + item.metadata["session_id"])
            action = pending.pop(0)
            if isinstance(action, Exception):
                raise action
            fields = dict(bank_id=bank_id, success=True, items_count=1, var_async=request.var_async,
                          operation_id=request.operation_id)
            return RetainResponse(**{**fields, **action})

        async def operation(api, bank_id, operation_id, **kwargs):
            statuses.append(operation_id)
            if status == "gone":
                raise NotFoundException()
            actual = status.pop(0) if isinstance(status, list) and len(status) > 1 else (
                status[0] if isinstance(status, list) else status)
            return SimpleNamespace(status=actual, operation_id=operation_id)

        captured = io.StringIO()
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.dict(module._append_capability_cache, clear=True))
            enter(patch.object(module, "_fetch_hindsight_api_version", return_value=version))
            enter(patch.object(MemoryApi, "retain_memories", retain))
            enter(patch.object(OperationsApi, "get_operation_status", operation))
            enter(patch.object(OperationsApi, "retry_operation", AsyncMock()))
            if quiet:
                stack.callback(module.logger.setLevel, module.logger.level)
                module.logger.setLevel(logging.ERROR)
            if denied:
                enter(patch.object(MemoryManager, "_owner_allows", return_value=False))
            enter(redirect_stdout(captured))
            enter(redirect_stderr(captured))
            args = parser.parse_args(["--yes", "--limit", str(limit)])
            rc = backfill._handle_cli(args)
            assert rc == expected, (label, rc, captured.getvalue())
            assert "private server detail" not in captured.getvalue()
            assert not pending and events.count("send sample") + events.count("send second") == len(actions), events
            assert backfill._imported("hindsight") == ["sample", "second"][:saved], (label, events)
            assert len(backfill._sent_turns("hindsight")) == (saved if turns is None else turns), (label, events)
            if expected_order is not None:
                assert events == expected_order, (label, events)
            if expected == 2:
                assert not state.get("live_since:hindsight") and not events
            if settings and settings.get("retain_async") and saved:
                assert statuses
            if saved == limit:
                assert "Nothing to import." in preview(backfill, parser)
                assert backfill._handle_cli(args) == 0 and len(events) == len(actions) + saved
        print("PASS", label)

    def preview(plugin, parser):
        with redirect_stdout(io.StringIO()) as output:
            assert plugin._handle_cli(parser.parse_args(["--dry-run"])) == 0
        return output.getvalue()

    ok = {}
    check("no version", [ok], version=None)
    check("append available", [ok])
    check("append refused, provider fallback successful", [AppendRefused(), ok])
    check("permanent failure after fallback", [Rejected()], version=None, expected=1, saved=0)
    check("rejection mentions retrying", [Rejected("retrying private server detail")], expected=1, saved=0)
    check("retry succeeds at shutdown", [TimeoutError(), ok],
          expected_order=["send sample", "send sample", "mark sample"])
    check("retry still pending", [TimeoutError(), TimeoutError()], expected=1, saved=0)
    check("retry rejected at shutdown", [TimeoutError(), Rejected("client was retrying")], expected=1, saved=0)
    check("quiet rejection", [TimeoutError(), Rejected()], quiet=True, expected=1, saved=0)
    for field, value in (("success", False), ("items_count", 0), ("bank_id", "other"), ("var_async", True),
                         ("operation_id", "unexpected")):
        check("invalid retry receipt " + field, [TimeoutError(), {field: value}], expected=1, saved=0)
    check("retention disabled", [], settings={"auto_retain": False}, expected=2, saved=0)
    check("caller denied", [], denied=True, expected=2, saved=0)
    check("failed initialization without warnings", [], settings={"recall_types": False}, quiet=True,
          expected=2, saved=0)
    check("batched tail", [ok], settings={"retain_every_n_turns": 2},
          expected_order=["send sample", "mark sample"])
    check("batched tail rejected", [Rejected()], settings={"retain_every_n_turns": 2}, expected=1, saved=0)
    check("session template", [ok], settings={"bank_id_template": "test-{session}"})
    check("two banks confirmed", [ok, ok], settings={"additional_banks": ["extra"]})
    check("async completed", [ok], settings={"retain_async": True})
    check("async batched tail", [ok], settings={"retain_async": True, "retain_every_n_turns": 2},
          status=["processing", "completed"])
    check("async missing receipt ID", [{"operation_id": None}], settings={"retain_async": True},
          expected=1, saved=0)
    check("async failed", [ok], settings={"retain_async": True}, status="failed", expected=1, saved=0)
    check("async status missing", [ok], settings={"retain_async": True}, status="gone", expected=1, saved=0)
    check("async shutdown retry unverified", [TimeoutError(), ok], settings={"retain_async": True},
          expected=1, saved=0)
    check("secondary bank rejected", [ok, Rejected()], settings={"additional_banks": ["second-bank"]},
          quiet=True, expected=1, saved=0)
    assert hashlib.sha256(history.read_bytes()).digest() == before, "history changed"

    db = SessionDB()
    db.create_session("second", "matrix")
    db.append_message("second", "user", "Any coffee?")
    db.append_message("second", "assistant", "Yes.")
    db.end_session("second", "user_exit")
    db.close()
    before = hashlib.sha256(history.read_bytes()).digest()
    check("no legacy switch resend", [ok, ok], version=None, limit=2, saved=2,
          expected_order=["send sample", "mark sample", "send second", "mark second"])
    check("stop at first shutdown retry", [TimeoutError(), ok], limit=2, expected=1,
          expected_order=["send sample", "send sample", "mark sample"])
    check("keep first session on second failure", [ok, TimeoutError(), Rejected()], limit=2, expected=1)
    assert hashlib.sha256(history.read_bytes()).digest() == before, "history changed"
    db = SessionDB()
    for n in range(2):
        db.append_message("second", "user", f"Another question {n}")
        db.append_message("second", "assistant", "OK")
    db.close()
    before = hashlib.sha256(history.read_bytes()).digest()
    check("multi-turn batch and tail", [ok, ok, ok], settings={"retain_every_n_turns": 2},
          limit=2, saved=2, turns=4)
    check("multi-turn omitted acknowledgement", [ok, ok, {"success": False}, ok], limit=2, expected=1)
    check("multi-turn transient then success", [ok, TimeoutError(), ok, ok, ok], limit=2, saved=2, turns=4)
    check("multi-turn partial secondary", [ok, ok, ok, ok, ok, Rejected(), ok],
          settings={"additional_banks": ["extra"]}, quiet=True, limit=2, expected=1)
    assert hashlib.sha256(history.read_bytes()).digest() == before, "history changed"
    print("PASS state.db unchanged")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hermes", type=Path)
    parser.add_argument("hindsight", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        plugins = home / "plugins"
        (plugins / "backfill").mkdir(parents=True)
        # Include sibling modules just as an installed plugin does, even when
        # another feature adds a module that the CLI imports lazily.
        for module in Path(__file__).resolve().parents[1].glob("*.py"):
            shutil.copyfile(module, plugins / "backfill" / module.name)
        shutil.copytree(args.hindsight, plugins / "hindsight", ignore=shutil.ignore_patterns(".git", "__pycache__"))
        (home / "config.yaml").write_text("memory:\n  provider: hindsight\n")
        (home / "hindsight").mkdir()
        sys.path[:0] = [str(args.hermes.resolve()), str(plugins)]
        env = {"HERMES_HOME": str(home), "HOME": str(home), "HERMES_DISABLE_LAZY_INSTALLS": "1", "UV_OFFLINE": "1"}
        with (patch.dict(os.environ, env, clear=True),
              patch("socket.socket.connect", side_effect=AssertionError("unexpected connection")) as connect):
            exercise(home)
            connect.assert_not_called()


if __name__ == "__main__":
    main()
