"""sync.sh v2 against a local bare remote: branch + PR mode, refusals, exit codes, .brain-state.json."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
SYNC = str(TOOLS / "bin" / "sync.sh")


def sh(*a, cwd=None, env=None, check=True):
    return subprocess.run(a, cwd=cwd, env=env, check=check, capture_output=True, text=True, stdin=subprocess.DEVNULL)


class SyncShTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.remote = self.tmp / "remote.git"
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.brain = self.tmp / "tx-brain"
        sh(str(TOOLS / "bin" / "new-brain.sh"), "testx", "TX", "Test X", str(self.brain))
        for k, v in (("user.email", "t@example.com"), ("user.name", "Test Lead"), ("commit.gpgsign", "false")):
            sh("git", "config", k, v, cwd=self.brain)
        sh("git", "remote", "add", "origin", str(self.remote), cwd=self.brain)
        sh("git", "push", "-q", "origin", "main", "inbox", cwd=self.brain)
        self.env = {**os.environ, "BRAIN_NO_PR": "1", "BRAIN_PERSON": "lead", "BRAIN_ROLE": "lead-dev"}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_sync(self, *a, **env):
        e = {**self.env, **env}
        return subprocess.run([SYNC, *a], cwd=self.brain, env=e,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, start_new_session=True)

    def state(self):
        return json.loads((self.brain / ".brain-state.json").read_text())

    def edit(self, text="\nA new line about ops.\n"):
        p = self.brain / "wiki/ops/overview.md"
        p.write_text(p.read_text() + text)

    def test_pull_writes_state_and_status_ok(self):
        r = self.run_sync("pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.state()
        self.assertTrue(s["last_pull_ok"])
        self.assertEqual(s["unpushed_commits"], 0)
        self.assertEqual(self.run_sync("status").stdout.strip(), "brain: up to date")
        self.assertIn(".brain-state.json", (self.brain / ".git/info/exclude").read_text())
        self.assertEqual(sh("git", "status", "--porcelain", cwd=self.brain).stdout, "")

    def test_lead_push_waits_for_yes_then_pushes_branch_not_main(self):
        self.run_sync("pull")
        self.edit()
        r = self.run_sync("push", BRAIN_TOPIC="ops-note")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("needs your yes", r.stdout)
        self.assertEqual(sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=self.brain).stdout.strip(), "brain/lead/ops-note")
        self.assertFalse(self.state()["last_push_ok"])
        st = self.run_sync("status")
        self.assertEqual(st.returncode, 1)
        self.assertIn("did not happen", st.stdout)
        self.assertIn("1 unpushed commit", st.stdout)
        r = self.run_sync("push", BRAIN_YES="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        heads = sh("git", "ls-remote", "--heads", str(self.remote)).stdout
        self.assertIn("refs/heads/brain/lead/ops-note", heads)
        main_remote = sh("git", "rev-parse", "main", cwd=self.remote).stdout
        main_local = sh("git", "rev-parse", "main", cwd=self.brain).stdout
        self.assertEqual(main_remote, main_local)  # main untouched
        self.assertTrue(self.state()["last_push_ok"])

    def test_intern_only_own_branch(self):
        sh("git", "switch", "-q", "-c", "brain/someone-else/x", cwd=self.brain)
        self.edit()
        r = self.run_sync("push", BRAIN_ROLE="intern", BRAIN_PERSON="asha")
        self.assertEqual(r.returncode, 1)
        self.assertIn("only your own branch", r.stderr)
        sh("git", "switch", "-q", "main", cwd=self.brain)
        r = self.run_sync("push", BRAIN_ROLE="intern", BRAIN_PERSON="asha", BRAIN_TOPIC="standup")
        self.assertEqual(r.returncode, 0, r.stderr)  # interns push their own branch without asking
        self.assertIn("brain/asha/standup", sh("git", "ls-remote", "--heads", str(self.remote)).stdout)

    def test_failing_check_commits_nothing(self):
        self.edit("\nCustomer phone 9876543210\n")
        before = sh("git", "rev-parse", "HEAD", cwd=self.brain).stdout
        r = self.run_sync("push", BRAIN_YES="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("check.py fails", r.stderr)
        self.assertNotIn("9876543210", r.stderr + r.stdout)
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.brain).stdout, before)
        self.assertFalse(self.state()["last_push_ok"])

    def test_refuses_main(self):
        sh("git", "commit", "-q", "--allow-empty", "-m", "x", cwd=self.brain)
        r = self.run_sync("push", BRAIN_YES="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("never push to main", r.stderr)

    def test_offline_pull_fails_loudly(self):
        sh("git", "remote", "set-url", "origin", str(self.tmp / "gone.git"), cwd=self.brain)
        r = self.run_sync("pull")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.state()["last_pull_ok"])


if __name__ == "__main__":
    unittest.main()
