"""Offline CLI regression with the installed Hermes manager, provider and SDK.

    python -I -B tests/run_hindsight_chunks.py /path/to/hermes-agent /path/to/hindsight

Use a temporary profile and intercept the SDK before its first network call.
"""
import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import os
import runpy
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


def exercise(home, repo):
    import backfill
    from backfill import engine, hindsight_checkpoint as checkpoint, hindsight_replay as replay
    from backfill.hindsight_adapter import Adapter
    from agent.memory_manager import MemoryManager
    from plugins.memory import import_provider_module
    provider_cls = import_provider_module("hindsight").HindsightMemoryProvider
    from hermes_cli.plugins_state import PluginState
    from hermes_state import SessionDB
    from hindsight_client_api.api.memory_api import MemoryApi
    from hindsight_client_api.models.retain_response import RetainResponse

    config = home / "hindsight" / "config.json"
    cfg = dict(mode="local_external", api_url="https://example.invalid", timeout=180,
               bank_id="fixture", retain_source="fixture-source", retain_tags=["machine:test"],
               auto_retain=True, retain_async=False)
    config.parent.mkdir()
    config.write_text(json.dumps(cfg), encoding="utf-8")
    parser = argparse.ArgumentParser()
    backfill._setup_cli(parser)
    state = PluginState("backfill")
    backfill._CTX = SimpleNamespace(state=state)
    flags = ["--hindsight-chunk-chars", "512"]
    # Force the non-interactive guard even when run by hand from a terminal.
    sys.stdin = io.StringIO()
    requests = []
    active = 0
    outcome = None

    def cli(*args, expected=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            rc = backfill._handle_cli(parser.parse_args(args))
        assert rc == expected, (args, rc, output.getvalue())
        return output.getvalue()

    async def retain(api, bank_id, req, *, _request_timeout):
        nonlocal active
        assert bank_id == "fixture" and _request_timeout == 180
        assert req.var_async is False and req.operation_id is None and len(req.items) == 1
        item = req.items[0]
        assert item.update_mode is None and item.document_id
        assert "session:" + item.metadata["session_id"] in item.tags and "machine:test" in item.tags
        assert item.metadata["source"] == "fixture-source"
        assert item.metadata["backfill_sha256"] == hashlib.sha256(item.content.actual_instance.encode()).hexdigest()
        assert 0 < len(item.content.actual_instance) <= 512
        assert state.get(checkpoint.KEY)["pending"] == item.document_id
        assert not active
        requests.append(item)
        active += 1
        try:
            await asyncio.sleep(0.001)
            if outcome is not None:
                result = outcome(item)
                if result is not None:
                    return result
            return RetainResponse(bank_id=bank_id, success=True, items_count=1, var_async=False)
        finally:
            active -= 1

    def seed(sid, turns, source="matrix"):
        db = SessionDB()
        db.create_session(sid, source)
        for user, reply in turns:
            db.append_message(sid, "user", user)
            db.append_message(sid, "assistant", reply)
        db.end_session(sid, "user_exit")
        db.close()

    def reset():
        for key in ("imported:hindsight", "turns:hindsight", "live_since:hindsight", checkpoint.KEY):
            state.set(key, None)
        requests.clear()

    long_text = "z" * 2500
    # A skipped source holds the same turn. It must not shadow the selected session during recovery.
    seed("excluded", [(long_text, "Saved.")], source="cron")
    seed("sample", [(long_text, "Saved.")])
    history = home / "state.db"
    before = hashlib.sha256(history.read_bytes()).digest()
    with patch.object(MemoryApi, "retain_memories", retain):
        assert "7 remaining" in cli(*flags, "--dry-run")
        assert not requests and not state.path.exists()
        cli(*flags, expected=2)
        with patch.object(engine, "active_provider_name", return_value="ordinary"):
            cli(*flags, "--yes", expected=2)
            cli("resolve-hindsight", "unknown", "--stored", expected=2)
        for argv in (["--yes"], ["status"], ["check"]):
            with patch.object(engine, "active_provider_name", side_effect=KeyboardInterrupt):
                try:
                    cli(*argv)
                except KeyboardInterrupt:
                    pass
                else:
                    raise AssertionError("ordinary Ctrl+C was swallowed")
        with checkpoint.lock(state):
            assert "lock" in cli(*flags, "--yes", expected=2)
            assert "lock" in cli("--yes", expected=2)
            assert "lock" in cli("resolve-hindsight", "unconfirmed", "--absent", expected=2)
        with patch.object(engine, "gateway_pid", return_value=123):
            assert "gateway is running" in cli(*flags, "--yes", expected=2)
        cli("--hindsight-chunk-chars", "0", "--yes", expected=2)
        cli("--hindsight-chunk-chars", "5", "--dry-run", expected=2)
        for change in (dict(retain_async=True), dict(auto_retain=False), dict(mode="local_embedded"),
                       dict(additional_banks=["other"]), dict(bank_id_template="{session}")):
            config.write_text(json.dumps({**cfg, **change}), encoding="utf-8")
            cli(*flags, "--yes", expected=2)
        config.write_text(json.dumps(cfg), encoding="utf-8")
        assert not requests and not state.path.exists()
        print("PASS dry run, confirmation, gateway and incompatible settings prevent writes")
        with patch.object(MemoryManager, "_owner_allows", return_value=False):
            cli(*flags, "--yes", expected=2)
        with patch.object(provider_cls, "initialize", side_effect=ValueError("private config detail")):
            assert "private config detail" not in cli(*flags, "--yes", expected=2)
        with patch.object(provider_cls, "_build_retain_kwargs", side_effect=TypeError("private content")):
            failure = cli(*flags, "--yes", expected=2)
            assert "private content" not in failure and "No request sent" in failure
        assert not requests and not state.path.exists()
        print("PASS denied, failed initialization and local preparation leave no live cutoff or pending write")

        original_mark = backfill._mark_done
        marked = []

        def track_mark(provider):
            callback = original_mark(provider)

            def mark(session):
                assert isinstance(session, engine.SessionPlan)
                assert state.get(checkpoint.KEY)["confirmed"] == 7
                marked.append(session.session_id)
                callback(session)
            return mark

        with patch.object(backfill, "_mark_done", track_mark):
            assert "Imported 1 session" in cli(*flags, "--yes")
        assert marked == ["sample"]
        ids = [i.document_id for i in requests]
        assert len(ids) == len(set(ids)) == 7 and not active
        assert [i.metadata["backfill_part"] for i in requests] == [str(n) for n in range(1, 8)]
        assert all(i.metadata["platform"] == "matrix" for i in requests)
        joined = [m for i in requests for m in json.loads(i.content.actual_instance)]
        assert "".join(m["content"] for m in joined if m["role"] == "user") == "User: " + long_text
        assert joined[-1]["content"] == "Assistant: Saved."
        assert state.get(checkpoint.KEY) is None and backfill._imported("hindsight") == ["sample"]
        assert len(backfill._sent_turns("hindsight")) == 1
        cli(*flags, "--yes")
        assert len(requests) == 7
        print("PASS seven serial single-item SDK calls, stable provenance, one checkpoint, no resends")

        reset()
        prepare = provider_cls._build_retain_kwargs

        def bad_third(*args, **kwargs):
            if len(requests) == 2:
                raise ValueError("invalid local encoding")
            return prepare(*args, **kwargs)

        with patch.object(provider_cls, "_build_retain_kwargs", bad_third):
            cli(*flags, "--yes", expected=2)
        record = state.get(checkpoint.KEY)
        assert record["confirmed"] == 2 and record["pending"] is None and len(requests) == 2
        cli(*flags, "--yes")
        assert [r.document_id for r in requests] == ids
        print("PASS local third-part failure resumes directly with no manual resolution")

        def timeout(item):
            if len(requests) == 3:
                raise TimeoutError("private server body")

        reset()
        outcome = timeout
        failure = cli(*flags, "--yes", expected=2)
        assert ids[2] in failure and "private server body" not in failure
        assert state.get(checkpoint.KEY)["confirmed"] == 2
        assert not backfill._sent_turns("hindsight") and not backfill._imported("hindsight")
        assert long_text[:100] not in state.path.read_text(encoding="utf-8-sig")
        assert ids[2] in cli("status")
        backfill._CTX = SimpleNamespace(state=PluginState("backfill"))
        cli(*flags, "--yes", expected=2)
        cli("--yes", expected=2)
        cli("--hindsight-chunk-chars", "400", "--yes", expected=2)
        cli("resolve-hindsight", ids[0], "--stored", expected=2)
        assert len(requests) == 3
        outcome = None
        snapshot = state.path.read_bytes()
        config.write_text(json.dumps({**cfg, "bank_id": "wrong"}), encoding="utf-8")
        cli("resolve-hindsight", ids[2], "--stored", expected=2)
        cli("resolve-hindsight", ids[2], "--absent", expected=2)
        assert state.path.read_bytes() == snapshot and len(requests) == 3
        config.write_text(json.dumps(cfg), encoding="utf-8")
        cli("resolve-hindsight", ids[2], "--stored")
        assert len(requests) == 3
        config.write_text(json.dumps({**cfg, "bank_id": "different"}), encoding="utf-8")
        cli(*flags, "--yes", expected=2)
        config.write_text(json.dumps(cfg), encoding="utf-8")
        assert "4 remaining" in cli(*flags, "--dry-run")
        cli(*flags, "--yes")
        assert [r.document_id for r in requests] == ids
        print("PASS ambiguous write blocks shutdown retry, default mode, changed plans and wrong resolution")
        print("PASS verified stored resumes after part three with the same IDs")

        reset()
        outcome = timeout
        cli(*flags, "--yes", expected=2)
        outcome = None
        legacy = state.get(checkpoint.KEY)
        del legacy["destination"]
        state.set(checkpoint.KEY, legacy)
        cli("resolve-hindsight", ids[2], "--absent")
        cli(*flags, "--yes")
        assert [r.document_id for r in requests] == ids[:3] + ids[2:]
        assert hashlib.sha256(history.read_bytes()).digest() == before
        print("PASS legacy recovery ignores an excluded copy, verified absent resends only the suffix, history unchanged")

        for bad in (dict(items_count=0), dict(success=False), dict(var_async=True),
                    dict(operation_id="unsettled"), dict(bank_id="wrong")):
            reset()

            def outcome(item):
                fields = dict(bank_id="fixture", success=True, items_count=1, var_async=False)
                return RetainResponse(**{**fields, **bad})

            cli(*flags, "--yes", expected=2)
            assert len(requests) == 1 and state.get(checkpoint.KEY)["pending"] == ids[0]
            assert not backfill._imported("hindsight")
        print("PASS five incomplete or inconsistent SDK acknowledgements stop further writes")

        # Interrupt the caller after the SDK returned and before the part
        # checkpoint. An exception inside the SDK event loop isn't Ctrl+C.
        send = Adapter.send

        def interrupted(*args):
            send(*args)
            raise KeyboardInterrupt

        reset()
        outcome = None
        with patch.object(Adapter, "send", interrupted):
            cli(*flags, "--yes", expected=130)
        assert len(requests) == 1 and state.get(checkpoint.KEY)["pending"] == ids[0]
        cli("--yes", expected=2)
        assert len(requests) == 1
        print("PASS interruption blocks an ordinary replay")

        reset()
        outcome = None
        saved = backfill._CTX.state.set

        def crash(key, value):
            if key == "turns:hindsight":
                raise KeyboardInterrupt
            saved(key, value)

        with patch.object(backfill._CTX.state, "set", crash):
            cli(*flags, "--yes", expected=130)
        assert len(requests) == 7 and state.get(checkpoint.KEY)["confirmed"] == 7
        assert not backfill._sent_turns("hindsight")
        complete = state.get(checkpoint.KEY)
        for legacy in (False, True):
            candidate = dict(complete)
            if legacy:
                del candidate["destination"]
            state.set("turns:hindsight", [])
            state.set(checkpoint.KEY, candidate)
            snapshot = state.path.read_bytes()
            for change in ({"bank_id": "different"}, {"api_url": "https://other.invalid"}):
                config.write_text(json.dumps({**cfg, **change}), encoding="utf-8")
                cli("--yes", expected=2)
                cli(*flags, "--yes", expected=2)
                assert state.path.read_bytes() == snapshot and len(requests) == 7
            config.write_text(json.dumps(cfg), encoding="utf-8")
            assert "pending" in cli(*flags, "--dry-run")
            assert state.path.read_bytes() == snapshot
            cli("--yes")
            assert len(requests) == 7 and len(backfill._sent_turns("hindsight")) == 1
            assert backfill._imported("hindsight") == ["sample"]
            assert state.get(checkpoint.KEY) is None
        print("PASS final ledger repair checks bank and endpoint, including old checkpoints, without another request")

        reset()
        state.set(checkpoint.KEY, {**complete, "confirmed": -1})
        snapshot = state.path.read_bytes()
        cli("--yes", expected=2)
        cli(*flags, "--yes", expected=2)
        assert not requests and state.path.read_bytes() == snapshot
        print("PASS malformed checkpoint blocks both import modes")

        # Real manager transcript redaction runs before partitioning. Only the
        # fake tool line identifies this synthetic token as sensitive.
        from agent import memory_manager
        secret = "synthetic-redaction-marker-12345"

        def scrub(text):
            return text.replace("managed=" + secret, "managed=[redacted]")

        raw = "x" * 390 + " " + secret + " end"
        turn = engine.Turn(raw, secret, [dict(role="user", content=raw, timestamp=1000),
                                        dict(role="tool", content="managed=" + secret),
                                        dict(role="assistant", content=secret, timestamp=1001)])
        session = engine.SessionPlan("safe", "matrix", 900, [turn], turn.messages)
        with patch.object(memory_manager, "_scrub", scrub):
            parts = list(replay._parts(Adapter.preview(), session, 512))
        joined = "".join(m["content"] for part in parts for m in json.loads(part.content))
        assert secret not in joined and joined.count("[redacted]") == 2 and "managed=" not in joined
        assert parts[0].timestamp.endswith("16:40+00:00") and parts[-1].timestamp.endswith("16:41+00:00")
        print("PASS transcript redaction precedes splitting, tool text excluded and original times preserved")
        branch = engine.SessionPlan("safe", "matrix", 900, [turn], turn.messages, parent_session_id="root")
        assert branch == session and repr(branch) == repr(session)
        item = Adapter.preview().prepare(branch, parts[0], 1, len(parts))
        assert {"session:safe", "parent:root"}.issubset(item["tags"])
        print("PASS optional lineage preserves the original plan comparison and adds a parent tag")

        reset()
        state.set("imported:hindsight", ["sample"])
        with contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(repo / "tests/seed_sessions.py"), run_name="__main__")
        before = hashlib.sha256(history.read_bytes()).digest()
        assert "12 remaining" in cli(*flags, "--dry-run")
        assert "Imported 6 session(s), 12 turn(s)" in cli(*flags, "--yes")
        assert len(requests) == len({i.document_id for i in requests}) == 12
        assert len({i.metadata["session_id"] for i in requests}) == 6
        assert len(backfill._sent_turns("hindsight")) == 12
        cli(*flags, "--yes")
        assert len(requests) == 12 and hashlib.sha256(history.read_bytes()).digest() == before
        print("PASS README fixture sent 12 single-item requests for six sessions, no switch duplicates or repeat sends")


def main():
    parser = argparse.ArgumentParser()
    for arg in ("core", "hindsight"):
        parser.add_argument(arg, type=lambda s: Path(s).expanduser().resolve())
    paths = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        for name, source in (("backfill", repo), ("hindsight", paths.hindsight)):
            shutil.copytree(source, home / "plugins" / name,
                            ignore=shutil.ignore_patterns(".git", "*.pyc", "__pycache__", ".env", ".venv", "tests"))
        (home / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
        sys.path[:0] = [str(paths.core), str(home / "plugins")]
        env = dict(HERMES_HOME=str(home), HOME=str(home), HERMES_DISABLE_LAZY_INSTALLS="1", UV_OFFLINE="1")
        with (patch.dict(os.environ, env, clear=True),
              patch("socket.socket.connect", side_effect=AssertionError("network forbidden")) as connect):
            exercise(home, repo)
            connect.assert_not_called()
    print("PASS no network connections")


if __name__ == "__main__":
    main()
