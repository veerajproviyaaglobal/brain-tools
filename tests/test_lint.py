import datetime as dt
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("lint", TOOLS / "bin" / "lint.py")
lint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lint)


def sh(*a, cwd=None):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class LintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.b = self.tmp / "b"
        sh(str(TOOLS / "bin/new-brain.sh"), "testx", "TX", "Test X", str(self.b))
        self.code = self.tmp / "app"
        self.code.mkdir()
        sh("git", "init", "-q", cwd=self.code)
        (self.code / "spec.md").write_text("v1\n")
        (self.code / "pay.ts").write_text("// see D-TX-007 and D-TX-001\n")
        sh("git", "add", "-A", cwd=self.code)
        sh("git", "-c", "user.email=a@example.com", "-c", "user.name=a", "-c", "commit.gpgsign=false", "commit", "-qm", "1", cwd=self.code)
        self.sha = sh("git", "rev-parse", "HEAD", cwd=self.code)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_drift_missing_orphan_due(self):
        p = self.b / "wiki/development/system.md"
        p.write_text(p.read_text().replace("source: null", "source: app@spec.md").replace("source_sha: null", f"source_sha: {self.sha[:7]}"))
        repos = {"app": self.code}
        self.assertEqual(lint.check_drift(self.b, repos), [])
        (self.code / "spec.md").write_text("v2\n")
        sh("git", "-c", "user.email=a@example.com", "-c", "user.name=a", "-c", "commit.gpgsign=false", "commit", "-qam", "2", cwd=self.code)
        self.assertEqual(len(lint.check_drift(self.b, repos)), 1)
        (self.b / "decisions/D-TX-001.md").write_text("x")
        self.assertEqual([m["id"] for m in lint.check_missing(self.b, repos, "TX")], ["D-TX-007"])
        (self.b / "wiki/research/lonely.md").write_text("---\nid: TX-LONELY\ntitle: L\nstatus: draft\n---\n# L\n")
        self.assertIn("wiki/research/lonely.md", [o["page"] for o in lint.check_orphans(self.b)])
        due = lint.check_due(self.b, dt.date(2026, 12, 16))
        self.assertTrue(any(d["page"] == "wiki/research/lonely.md" for d in due))


if __name__ == "__main__":
    unittest.main()
