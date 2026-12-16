import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("health", TOOLS / "bin" / "health.py")
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)


class HealthTests(unittest.TestCase):
    def test_signals_and_trend(self):
        d = Path(tempfile.mkdtemp())
        (d / "onelocal.sync.json").write_text(json.dumps({"finished": "2026-12-16T10:00:00Z", "held_skipped": True}))
        (d / "onelocal.reconcile.json").write_text(json.dumps({"drift": 2, "desired_items": 300}))
        (d / "onelocal.evals.json").write_text(json.dumps({"recall_at_k": 80, "trap_pass_rate": 100, "permission_leaks": 1}))
        (d / "contechos.sync.json").write_text(json.dumps({"error": "cognify failed"}))
        (d / "audit.json").write_text(json.dumps({"mode": "online", "held": ["abc"], "flags": [
            {"repo": "onelocal-brain", "sha": "abcdef1234", "kind": "direct-push", "severity": "hold", "detail": "no PR"},
            {"repo": "onelocal-brain", "sha": "bbbbbbb", "kind": "unsigned", "severity": "warn", "detail": "unsigned"}]}))
        md, state = h.render(*h.load(d), {"drift": {"onelocal": 1}, "recall": {"onelocal": 90}})
        self.assertIn("drift 2 (second day in a row)", md)
        self.assertIn("1 permission leak(s)", md)
        self.assertIn("recall@k fell 90 → 80", md)
        self.assertIn("contechos**: sync failed: cognify failed", md)
        self.assertIn("direct-push", md.split("## Brains")[0])
        self.assertNotIn("unsigned", md.split("## Brains")[0])
        self.assertEqual(state["drift"]["onelocal"], 2)
        md2, _ = h.render({}, {}, {}, {})
        self.assertIn("Nothing. All green.", md2)


if __name__ == "__main__":
    unittest.main()
