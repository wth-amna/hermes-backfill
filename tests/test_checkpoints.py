"""Exercise the registered CLI's real checkpoint callback with an ordinary provider."""
import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("backfill", root / "__init__.py")
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)
engine = plugin.engine


class State(dict):
    set = dict.__setitem__


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.parser = argparse.ArgumentParser()
        plugin._setup_cli(self.parser)
        self.state = State({"imported:other": ["existing"], "turns:other": ["prior"]})
        self.manager = Mock(providers=[])
        self.manager.flush_pending.return_value = True
        db = Mock()
        db.list_sessions_rich.return_value = [
            dict(id="root", started_at=1, end_reason="compression"),
            dict(id="tip", started_at=2, parent_session_id="root"),
            dict(id="branch", started_at=3, parent_session_id="tip"),
        ]
        db.get_compression_chain.return_value = ["root", "tip"]
        pair = [dict(role="user", content="tea"), dict(role="assistant", content="yes")]
        db.get_messages_as_conversation.side_effect = lambda sid, **kw: (
            pair if sid == "tip" else pair + [dict(role="user", content="coffee"), dict(role="assistant", content="no")])
        for target, name, value in (
            (plugin, "_CTX", SimpleNamespace(state=self.state)), (plugin, "_session_db", lambda: db),
            (engine, "_is_summary", lambda msg: False), (engine, "active_provider_name", lambda: "ordinary"),
            (engine, "gateway_pid", lambda: None), (engine, "now", lambda: 100),
            (engine, "open_manager", lambda *a, **kw: self.manager),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)

    def cli(self, *args):
        with redirect_stdout(io.StringIO()):
            return plugin._handle_cli(self.parser.parse_args(args))

    def test_compressed_chain_copied_turn_and_rerun(self):
        self.assertEqual(self.cli("--dry-run"), 0)
        self.manager.sync_all.assert_not_called()
        self.assertEqual(self.cli("--yes", "--limit", "1"), 0)
        self.assertEqual(plugin._imported("ordinary"), ["root", "tip"])
        self.assertEqual(self.cli("--yes"), 0)
        self.assertEqual(self.cli("--yes"), 0)
        self.assertEqual(self.manager.sync_all.call_count, 2)
        self.assertEqual(plugin._imported("ordinary"), ["root", "tip", "branch"])
        self.assertEqual(plugin._sent_turns("ordinary"), [engine.turn_key(engine.Turn(u, a, []))
                                                         for u, a in [("tea", "yes"), ("coffee", "no")]])
        self.assertEqual(self.state["last_run:ordinary"], 100)
        self.assertEqual(plugin._imported("other"), ["existing"])
        self.assertEqual(plugin._sent_turns("other"), ["prior"])

    def test_second_flush_failure_keeps_first_session(self):
        self.manager.flush_pending.side_effect = [True, False]
        self.assertEqual(self.cli("--yes"), 1)
        self.assertEqual(plugin._imported("ordinary"), ["root", "tip"])
        self.assertEqual(len(plugin._sent_turns("ordinary")), 1)
        self.manager.shutdown_all.assert_called_once()

    def test_shutdown_loss_rolls_back_only_current_provider(self):
        self.manager.shutdown_all.side_effect = lambda: logging.getLogger("ordinary").warning("abandoning 1 pending")
        self.assertEqual(self.cli("--yes"), 1)
        self.assertEqual(plugin._imported("ordinary"), [])
        self.assertEqual(plugin._sent_turns("ordinary"), [])
        self.assertIsNone(plugin._live_since("ordinary"))
        self.assertEqual(plugin._imported("other"), ["existing"])
        self.assertEqual(plugin._sent_turns("other"), ["prior"])

    def test_interrupt_during_planning_propagates(self):
        with patch.object(plugin, "_session_db", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("--yes")
        self.manager.sync_all.assert_not_called()


if __name__ == "__main__":
    unittest.main()
