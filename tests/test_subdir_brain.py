"""A brain in a sub-folder of a code repo (the ContechOS shape: <repo>/brain). One test per tool that runs git with
repo-relative paths or archives the repo: check, brain-sync, lint, render-digest, audit, decision-scan."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures_git as fx  # noqa: E402
from test_core import FakeCognee  # noqa: E402

audit = fx.load_bin("audit.py")
ds = fx.load_bin("decision-scan.py")
sync = fx.load_bin("brain-sync.py")
lint = fx.load_bin("lint.py")
digest = fx.load_bin("render-digest.py")
NOW = "2026-12-17T20:30:00Z"


class SubdirBase(unittest.TestCase):
    def setUp(self):
        self.ws = fx.Workspace()
        self.repo = fx.make_subdir_brain(self.ws.tmp, "demo", "DM", self.ws.matrix)
        self.brain = self.repo / "brain"

    def tearDown(self):
        self.ws.cleanup()

    def code_commit(self, msg="code only") -> str:
        return fx.commit(self.repo, {"src/app.ts": f"export const app = '{msg}';\n"}, msg)

    def log_file(self) -> str:
        return "brain/log/" + sorted((self.brain / "log").glob("*.md"))[0].name


class CheckInSubdir(SubdirBase):
    def test_raw_append_only_sees_brain_relative_paths(self):
        fx.commit(self.repo, {"brain/raw/answers/a.md": "as received\n"}, "raw")
        base = fx.git(self.repo, "rev-parse", "HEAD")
        fx.commit(self.repo, {"brain/raw/answers/a.md": "edited\n"}, "edit raw")
        r = subprocess.run([sys.executable, str(fx.BIN / "check.py"), "--root", str(self.brain), "--no-write",
                            "--base", base], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("raw/answers/a.md: raw/ is append-only", r.stdout)


class SyncInSubdir(SubdirBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeCognee()
        self.ledger = self.ws.tmp / "ledger.json"
        sync._client = lambda a: self.fake

    def run_sync(self, *extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = sync.main(["--brain", str(self.brain), "--dataset-id", "ds", "--ledger", str(self.ledger), *extra])
        return code, buf.getvalue()

    def test_only_the_brain_folder_is_synced_and_code_commits_change_nothing(self):
        code, out = self.run_sync()
        self.assertEqual(code, 0, out)
        self.assertIn("brain-sync demo-app/brain", out)
        keys = json.loads(self.ledger.read_text())["items"]
        self.assertTrue(keys and all(not k.startswith(("brain/", "src/")) for k in keys), list(keys)[:5])
        seeded = dict(self.fake.items)
        self.code_commit()                       # HEAD moves, the brain does not
        self.fake.calls.clear()
        code, out = self.run_sync()
        self.assertEqual(code, 0, out)
        self.assertEqual([c for c in self.fake.calls if c[0] in ("add", "forget")], [])
        self.assertEqual(self.fake.items, seeded)


class LintInSubdir(SubdirBase):
    def test_since_and_drift_read_paths_from_the_right_place(self):
        gq = self.brain / "evals/golden-questions.yaml"
        gq.write_text(gq.read_text() + "  - id: G-900\n    type: single-fact\n    question: What is the plan?\n"
                      "    expect: [plan]\n    sections: [\"wiki/product/plan.md#summary\"]\n")
        since = fx.commit(self.repo, {"brain/evals/golden-questions.yaml": gq.read_text()}, "golden")
        plan = self.brain / "wiki/product/plan.md"
        fx.commit(self.repo, {"brain/wiki/product/plan.md": plan.read_text() + "\nMore.\n"}, "plan")
        hits = lint.check_questions(self.brain, since)
        self.assertEqual([h["id"] for h in hits], ["G-900"])
        # drift: a source path is from the repo root even when the clone given is the brain sub-folder
        sha = fx.git(self.repo, "log", "-1", "--format=%H", "--", "src/app.ts")
        page = self.brain / "wiki/development/system.md"
        page.write_text(page.read_text().replace("source: null", "source: app@src/app.ts")
                        .replace("source_sha: null", f"source_sha: {sha[:7]}"))
        self.assertEqual(lint.check_drift(self.brain, {"app": self.brain}), [])
        self.code_commit("v2")
        drift = lint.check_drift(self.brain, {"app": self.brain})
        self.assertEqual(len(drift), 1)
        self.assertTrue(drift[0]["problem"].startswith("changed since"), drift)


class DigestInSubdir(SubdirBase):
    def test_hint_is_the_sub_folder_and_commit_is_the_brains(self):
        brain_sha = fx.git(self.repo, "rev-parse", "--short=7", "HEAD")
        self.code_commit()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = digest.main(["--brain", str(self.brain), "--repo", str(self.repo), "--write"])
        self.assertEqual(code, 0, out.getvalue())
        text = (self.repo / "AGENTS.md").read_text()
        self.assertIn("`brain/index.md`", text)
        self.assertIn(f"Made from brain commit {brain_sha}.", text)


class AuditInSubdir(SubdirBase):
    def setUp(self):
        super().setUp()
        self.ws.add({"name": "demo-app", "path": "demo-app", "prefix": "DM", "subdir": "brain"})
        self.cfg = str(self.ws.config())
        self.run_audit()   # baseline

    def run_audit(self) -> dict:
        out = self.ws.tmp / "audit.json"
        audit.main(["run", "--config", self.cfg, "--offline", "--json", str(out)])
        return json.loads(out.read_text())

    def test_only_brain_commits_are_audited_on_the_brain_tree(self):
        self.code_commit()
        rep = self.run_audit()
        self.assertEqual(rep["flags"], [], "a code-only push is not the brain audit's business")
        log = self.log_file()
        text = fx.git(self.repo, "show", f"main:{log}")
        fx.commit(self.repo, {log: text + "\n- 2026-12-16: via PR\n"}, "log via PR", branch="brain/lead/log")
        merge = fx.merge_pr(self.repo, "brain/lead/log", 3)
        rep = self.run_audit()
        kinds = {f["kind"] for f in rep["flags"] if f["sha"] == merge}
        self.assertNotIn("check-failed", kinds, rep["flags"])   # check.py ran on brain/, not on the repo root
        self.assertIn("review-not-checked", kinds)
        sha = fx.commit(self.repo, {log: text + "\n- 2026-12-17: straight to main\n"}, "direct")
        rep = self.run_audit()
        self.assertIn("direct-push", {f["kind"] for f in rep["flags"] if f["sha"] == sha})


class ScanInSubdir(SubdirBase):
    def setUp(self):
        super().setUp()
        self.ws.add({"name": "demo-app", "path": "demo-app", "prefix": "DM", "subdir": "brain"})
        self.cfg = str(self.ws.config())

    def scan(self, cmd="run") -> dict:
        out = self.ws.tmp / "scan.json"
        ds.main([cmd, "--config", self.cfg, "--offline", "--json", str(out), "--now", NOW])
        return json.loads(out.read_text())

    def test_cards_read_and_written_under_the_sub_folder(self):
        name, text = fx.card(fx.ULIDS[0], "Cache product images on device")
        fx.commit(self.repo, {f"brain/inbox/{name}": text}, "card", branch="claude/a")
        out = self.scan()
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["prs"][0]["cards"], [fx.ULIDS[0]])
        branch = "bot/confirm-lead-dev"
        self.assertIn(name, fx.git(self.repo, "ls-tree", "--name-only", f"{branch}:brain/inbox"))
        prf = self.ws.tmp / "out" / "prs" / "demo-app" / "bot__confirm-lead-dev.json"
        pr = json.loads(prf.read_text())
        pr["body"] = pr["body"].replace(f"- [ ] accept `{fx.ULIDS[0]}`", f"- [x] accept `{fx.ULIDS[0]}`")
        prf.write_text(json.dumps(pr))
        out = self.scan("apply")
        self.assertEqual(out["applied"][0]["id"], "D-DM-001", out)
        files = fx.git(self.repo, "ls-tree", "-r", "--name-only", branch).splitlines()
        self.assertIn("brain/decisions/D-DM-001.md", files)
        self.assertNotIn(f"brain/inbox/{name}", files)
        self.assertFalse([f for f in files if f.startswith(("inbox/", "decisions/", "log/"))], "nothing at the root")
        self.assertIn("D-DM-001", fx.git(self.repo, "show", f"{branch}:brain/decisions/index.md"))
        fx.git(self.repo, "checkout", "-q", branch)
        try:
            r = subprocess.run([sys.executable, str(fx.BIN / "check.py"), "--root", str(self.brain), "--no-write",
                                "--quiet"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        finally:
            fx.git(self.repo, "checkout", "-q", "main")


class OnlineScanInSubdir(unittest.TestCase):
    """Online: reads and the bot's commit go through ghapi under brain/ (fake transport, nothing reaches GitHub)."""

    def setUp(self):
        self.ws = fx.Workspace()
        self.ws.add({"name": "demo-app", "github": "proviyaa/demo-app", "path": "nowhere", "prefix": "DM",
                     "subdir": "brain"})
        self.cfg = str(self.ws.config())
        for k, v in (("GITHUB_TOKEN", "read-token"), ("BRAIN_BOT_TOKEN", "bot-token")):
            os.environ[k] = v
        self.fake = fx.FakeTransport()
        name, text = fx.card(fx.ULIDS[0], "Cache product images on device")
        self.name = name
        R = r"/repos/proviyaa/demo-app"
        self.fake.add("GET", R + "/branches", [{"name": "main", "commit": {"sha": "a" * 40}},
                                               {"name": "claude/x", "commit": {"sha": "b" * 40}}])
        self.fake.add("GET", R + "/contents/brain/inbox",
                      lambda p, b: [{"type": "file", "name": name, "path": f"brain/inbox/{name}"}] if "b" * 40 in p else [])
        self.fake.add("GET", R + f"/contents/brain/inbox/{name}", {"content": base64.b64encode(text.encode()).decode()})
        self.fake.add("GET", R + "/pulls", [])
        self.fake.add("GET", R + "/git/ref/heads/bot/confirm-lead-dev", ({"message": "Not Found"}), 404)
        self.fake.add("GET", R + "/git/commits/" + "a" * 40, {"tree": {"sha": "t" * 40}})
        self.fake.add("POST", R + "/git/trees", {"sha": "u" * 40})
        self.fake.add("POST", R + "/git/commits", {"sha": "c" * 40})
        self.fake.add("POST", R + "/git/refs", {"ref": "refs/heads/bot/confirm-lead-dev"})
        self.fake.add("POST", R + "/pulls", {"number": 12, "head": {"ref": "bot/confirm-lead-dev"}, "body": ""})
        self.fake.add("POST", R + r"/pulls/12/requested_reviewers", {})
        ghapi = sys.modules["ghapi"]
        self.real = ds.GitHub
        ds.GitHub = lambda env: ghapi.GitHub(env, transport=self.fake, sleep=lambda s: None)

    def tearDown(self):
        ds.GitHub = self.real
        for k in ("GITHUB_TOKEN", "BRAIN_BOT_TOKEN"):
            os.environ.pop(k, None)
        self.ws.cleanup()

    def test_online_paths_carry_the_sub_folder(self):
        out = self.ws.tmp / "scan.json"
        ds.main(["run", "--config", self.cfg, "--json", str(out), "--now", NOW, "--no-apply"])
        res = json.loads(out.read_text())
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["prs"][0]["cards"], [fx.ULIDS[0]])
        tree = next(b for m, p, b, h in self.fake.calls if m == "POST" and p.endswith("/git/trees"))
        self.assertEqual([e["path"] for e in tree["tree"]], [f"brain/inbox/{self.name}"])


if __name__ == "__main__":
    unittest.main()
