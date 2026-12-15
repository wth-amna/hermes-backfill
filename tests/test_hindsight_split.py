"""Offline checks for serialized Hindsight limits. Only the Python standard library is needed."""
import importlib.util
import json
from pathlib import Path
import random
import sys
import unittest


def load_plugin():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("backfill", root / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)


load_plugin()
from backfill import hindsight_replay as replay  # noqa: E402
from backfill.engine import BackfillError  # noqa: E402


def messages(user, reply="OK"):
    return [{"role": "user", "content": user, "timestamp": "2026-01-01T00:00:00+00:00"},
            {"role": "assistant", "content": reply, "timestamp": "2026-01-01T00:00:02+00:00"}]


class SplitTests(unittest.TestCase):
    def check_parts(self, pair, limit):
        groups = list(replay.split(pair, limit))
        self.assertTrue(groups)
        output = []
        for group in groups:
            body = json.dumps(group, ensure_ascii=False)
            self.assertLessEqual(len(body), limit)
            output.extend(json.loads(body))
        self.assertEqual([m["role"] for m in output], sorted((m["role"] for m in output), reverse=True))
        for original in pair:
            same = [m for m in output if m["role"] == original["role"]]
            self.assertEqual("".join(m["content"] for m in same), original["content"])
            self.assertEqual({m["timestamp"] for m in same}, {original["timestamp"]})
        return len(groups)

    def test_exact_serialized_boundary(self):
        room = 512 - len(json.dumps(messages(""), ensure_ascii=False))
        for delta in (-1, 0, 1):
            n = self.check_parts(messages("雪" * (room + delta)), 512)
            self.assertEqual(n, 1 if delta <= 0 else 2)

    def test_escaping_and_unicode(self):
        rng = random.Random(127)
        for _ in range(100):
            pair = messages(*("".join(rng.choices('a雪➜é🙂\t\n\r "⛅\\.', k=rng.randrange(1, 1400)))
                              for _ in range(2)))
            self.check_parts(pair, rng.choice([192, 384, 512, 1024]))

    def test_unsafe_or_impossible(self):
        for text, limit in [("x", None), ("x", 0), ("x", 1), ("", 512), ("a\x00", 512), ("a\ud800", 512),
                            ("⟦hs-att:0123456789ab⟧", 512)]:
            with self.assertRaises(BackfillError):
                list(replay.split(messages(text), limit))


if __name__ == "__main__":
    unittest.main()
