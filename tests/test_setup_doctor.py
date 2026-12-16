"""Tests for brain-setup, brain-doctor, brain-hook and render-hooks. Everything runs in a fake HOME in a temp dir,
with throwaway git repos; nothing touches the real HOME, the network or the user's git config. Run:
python3 -m unittest discover -s brain-tools/tests"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent.parent
BIN = TOOLS / "bin"
sys.path.insert(0, str(TOOLS / "lib"))

KEY = "ck_TESTKEY_never_print_9f8e7d6c5b4a"
NEW_KEY = "ck_NEWKEY_typed_in_getpass_1a2b3c4d"


def load_bin(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py") + "_t", BIN / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class World:
    """A fake Mac: HOME with ~/.cognee/.env, ~/.claude, ~/.codex, ~/.agents; a One Local brain (hard-off, old paths,
    workspace-AGENTS.md), a One Local workspace (not git) with a copied CLAUDE.md and one code repo, a ContechOS brain,
    datasets.json with real UUIDs, machine.yaml."""

    _cache: Path | None = None

    @classmethod
    def template(cls) -> Path:
        if cls._cache is None:
            base = Path(tempfile.mkdtemp(prefix="bs-tpl-"))
            env = {**os.environ, "BRAIN_ACCESS_MATRIX": str(base / "none.yaml"), **cls.git_env(base)}
            for slug, prefix in (("onelocal", "OL"), ("contechos", "CX")):
                subprocess.run([str(BIN / "new-brain.sh"), slug, prefix, slug.title(), str(base / f"{slug}-brain")],
                               check=True, capture_output=True, env=env)
            ol = base / "onelocal-brain"
            man = ol / "schema" / "brain.manifest.yaml"
            man.write_text(man.read_text().replace("old_paths: []", 'old_paths: ["bible/", "05-decisions.md"]'))
            (ol / "schema" / "workspace-AGENTS.md").write_text("# One Local workspace rules\n\nNever touch the live DB.\n")
            subprocess.run(["git", "add", "-A"], cwd=ol, check=True, env=env)
            subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "ws"], cwd=ol, check=True, env=env)
            cls._cache = base
        return cls._cache

    @staticmethod
    def git_env(tmp: Path) -> dict:
        cfg = tmp / "gitconfig"
        cfg.write_text("[init]\n\tdefaultBranch = main\n")
        return {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bs-"))
        self.home = self.tmp / "home"
        self.env = {**os.environ, "HOME": str(self.home), **self.git_env(self.tmp)}
        self.env.pop("COGNEE_CAPTURE", None)
        self.env.pop("COGNEE_API_KEY", None)
        tpl = self.template()
        b = self.home / "brains"
        shutil.copytree(tpl / "onelocal-brain", b / "onelocal-brain", symlinks=True)
        shutil.copytree(tpl / "contechos-brain", b / "contechos-brain", symlinks=True)
        self.ol_brain, self.cx_brain = b / "onelocal-brain", b / "contechos-brain"
        self.ws = self.home / "work" / "onelocal"
        self.ws.mkdir(parents=True)
        (self.ws / "CLAUDE.md").write_text("# old copied workspace rules\n")
        self.app = self.ws / "app"
        self.app.mkdir()
        with self.patched_env():
            git(self.app, "init", "-q", "-b", "main")
            shutil.copy(self.ol_brain / "AGENTS.md", self.app / "AGENTS.md")
            (self.app / "CLAUDE.md").write_text("@AGENTS.md\n")
            git(self.app, "add", "-A")
            git(self.app, "-c", "commit.gpgsign=false", "commit", "-qm", "init")
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        state = {"last_pull_ok": True, "last_pull_at": now, "last_push_ok": True, "unpushed_commits": 0, "pending_cards": 0, "last_error": None}
        for br in (self.ol_brain, self.cx_brain):
            (br / ".brain-state.json").write_text(json.dumps(state))
        cog = self.home / ".cognee"
        cog.mkdir(mode=0o700)
        (cog / ".env").write_text(f"COGNEE_CAPTURE=true\nCOGNEE_BASE_URL=https://tenant.example.com\nCOGNEE_API_KEY={KEY}\n")
        os.chmod(cog / ".env", 0o644)
        (self.home / ".claude" / "skills" / "foo").mkdir(parents=True)
        (self.home / ".claude" / "skills" / "foo" / "SKILL.md").write_text("# foo skill\n")
        (self.home / ".claude" / "CLAUDE.md").write_text("# my global rules\n")
        (self.home / ".agents" / "skills" / "foo").mkdir(parents=True)
        (self.home / ".agents" / "skills" / "foo" / "SKILL.md").write_text("# foo skill (old copy)\n")
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "AGENTS.md").write_text("# my global rules\n")
        (self.home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}))
        self.ds = {"version": 1, "projects": {
            "onelocal": {"brain": str(uuid.uuid4()), "sessions": str(uuid.uuid4()), "active": "brain"},
            "contechos": {"brain": str(uuid.uuid4()), "sessions": str(uuid.uuid4()), "active": "brain"}},
            "org": str(uuid.uuid4()), "restricted": str(uuid.uuid4())}
        org = self.home / "brains" / "org-brain"
        org.mkdir()
        (org / "datasets.json").write_text(json.dumps(self.ds))
        pb = self.home / ".proviyaa-brain"
        pb.mkdir()
        (pb / "machine.yaml").write_text(f"""version: 1
person:
  role: lead-dev
  git_name: "Lead Dev"
  git_email: "lead@proviyaa.com"
  own_mac: true
org_brain: {org}
personal_folders: []
projects:
  onelocal:
    brain: {self.ol_brain}
    workspace: {self.ws}
    workspace_rules: true
    repos:
      - {self.app}
  contechos:
    brain: {self.cx_brain}
""")

    @contextlib.contextmanager
    def patched_env(self):
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(self.env)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(old)

    def run(self, script, *args, stdin=None, cwd=None):
        r = subprocess.run([sys.executable, str(BIN / script), *args], env=self.env, capture_output=True, text=True,
                           input=stdin, cwd=cwd or self.tmp)
        return r.returncode, r.stdout + r.stderr

    def setup(self, *args):
        return self.run("brain-setup.py", "--offline", *args)

    def doctor(self):
        return self.run("brain-doctor.py", "--offline")

    def snapshot(self) -> dict:
        out = {}
        for p in sorted(self.tmp.rglob("*")):
            if ".git" in p.parts and p.name not in ("config", "exclude"):
                continue
            if p.is_symlink():
                out[str(p)] = ("link", os.readlink(p))
            elif p.is_file():
                out[str(p)] = ("file", p.read_bytes(), p.stat().st_mode & 0o777)
            else:
                out[str(p)] = ("dir",)
        return out

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def tearDownModule():
    if World._cache:
        shutil.rmtree(World._cache, ignore_errors=True)


def rows(out: str, check: str) -> list[str]:
    return [ln for ln in out.splitlines() if f"  {check}" in ln]


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def tearDown(self):
        self.w.close()

    def test_dry_run_writes_nothing(self):
        before = self.w.snapshot()
        code, out = self.w.setup()
        self.assertIn("DRY RUN", out)
        self.assertIn("would link", out)
        self.assertEqual(before, self.w.snapshot())
        self.assertNotIn(KEY, out)

    def test_apply_is_idempotent_and_backs_up(self):
        code, out = self.w.setup("--apply")
        self.assertNotIn(KEY, out)
        self.assertEqual(code, 0, out)
        backups = list((self.w.home / ".proviyaa-brain" / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        b = backups[0]
        self.assertTrue((b / str(self.w.home / ".cognee" / ".env").lstrip("/")).is_file())
        self.assertEqual((b / str(self.w.ws / "CLAUDE.md").lstrip("/")).read_text(), "# old copied workspace rules\n")
        self.assertTrue((b / str(self.w.home / ".agents" / "skills" / "foo" / "SKILL.md").lstrip("/")).is_file())
        # the global env: plan block, machine values kept, old capture=true gone, mode 600
        envp = self.w.home / ".cognee" / ".env"
        text = envp.read_text()
        self.assertEqual(envp.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"COGNEE_API_KEY={KEY}", text)
        self.assertNotIn("COGNEE_CAPTURE=true", text)
        self.assertNotIn("=false  ", text)  # no inline comments on value lines
        # links
        self.assertEqual(os.readlink(self.w.ws / "CLAUDE.md"), str(self.w.ol_brain / "schema" / "workspace-AGENTS.md"))
        self.assertTrue((self.w.home / ".agents" / "skills" / "foo").is_symlink())
        self.assertTrue((self.w.home / ".codex" / "AGENTS.md").is_symlink())
        # settings + envrc + exclude
        s = json.loads((self.w.app / ".claude" / "settings.local.json").read_text())
        ids = json.loads(s["env"]["COGNEE_PLUGIN_READ_DATASET_IDS"])
        self.assertEqual(ids, [self.w.ds["projects"]["onelocal"]["brain"], self.w.ds["projects"]["onelocal"]["sessions"], self.w.ds["org"]])
        self.assertIn("Bash(gh pr merge*)", s["permissions"]["ask"])  # lead 17 Dec: merges ask, never denied
        self.assertNotIn("Bash(gh pr merge*)", s["permissions"]["deny"])
        self.assertIn("mcp__*cognee*__remember", s["permissions"]["deny"])
        cx = json.loads((self.w.cx_brain / ".claude" / "settings.local.json").read_text())
        self.assertNotIn("mcp__*cognee*__remember", cx["permissions"]["deny"])
        self.assertNotIn("guard --scope hard-off", json.dumps(cx["hooks"]))
        self.assertIn("export COGNEE_CAPTURE=false", (self.w.app / ".envrc").read_text())
        exclude = (self.w.app / ".git" / "info" / "exclude").read_text()
        self.assertIn(".envrc", exclude)
        self.assertIn(".brain-state.json", exclude)
        hooks = json.loads((self.w.home / ".codex" / "hooks.json").read_text())["hooks"]
        self.assertIn("echo mine", json.dumps(hooks["Stop"]))          # the person's own hook is kept
        self.assertIn("brain-hook.py", json.dumps(hooks["SessionStart"]))
        self.assertTrue((self.w.home / ".codex" / "rules" / "proviyaa-brain.rules").is_file())
        self.assertEqual(git(self.w.app, "config", "--local", "user.email").strip(), "lead@proviyaa.com")
        # second run: nothing to change, no new backup
        before = self.w.snapshot()
        code2, out2 = self.w.setup("--apply")
        self.assertIn("0 change(s).", out2)
        self.assertEqual(len(list((self.w.home / ".proviyaa-brain" / "backups").iterdir())), 1)
        self.assertEqual(before, self.w.snapshot())
        self.assertEqual(code2, 0, out2)

    def test_key_prompt_never_echoed(self):
        envp = self.w.home / ".cognee" / ".env"
        envp.write_text("COGNEE_BASE_URL=https://tenant.example.com\n")
        setup = load_bin("brain-setup.py")
        buf = io.StringIO()
        with self.w.patched_env(), contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), \
                mock.patch.object(setup, "interactive", return_value=True), \
                mock.patch.object(setup, "ask_secret", return_value=NEW_KEY) as asked:
            setup.main(["--apply", "--only", "key"])
        self.assertEqual(asked.call_count, 1)
        self.assertNotIn(NEW_KEY, buf.getvalue())
        self.assertIn(f"COGNEE_API_KEY={NEW_KEY}", envp.read_text())
        self.assertEqual(envp.stat().st_mode & 0o777, 0o600)
        # a key already there: never asked again
        with self.w.patched_env(), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(setup, "interactive", return_value=True), \
                mock.patch.object(setup, "ask_secret", return_value="x") as asked2:
            setup.main(["--apply", "--only", "key"])
        self.assertEqual(asked2.call_count, 0)

    def test_placeholder_uuids_skip_dataset_step(self):
        ds = dict(self.w.ds, projects={"onelocal": {"brain": "<onelocal-brain-uuid>", "sessions": "<x>", "active": "brain"}})
        (self.w.home / "brains" / "org-brain" / "datasets.json").write_text(json.dumps(ds))
        code, out = self.w.setup("--apply", "--only", "project-env")
        self.assertIn("dataset step skipped", out)
        s = json.loads((self.w.app / ".claude" / "settings.local.json").read_text())
        self.assertNotIn("COGNEE_PLUGIN_READ_DATASET_IDS", s["env"])
        self.assertEqual(s["env"]["COGNEE_CAPTURE"], "false")

    def test_only_steps_by_number_and_name(self):
        code, out = self.w.setup("--only", "2,mcp")
        self.assertIn("[2] plugins", out)
        self.assertIn("[4] mcp", out)
        self.assertIn("claude mcp add --scope user", out)
        self.assertNotIn("[1] key", out)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        code, out = self.w.setup("--apply")
        self.assertEqual(code, 0, out)

    def tearDown(self):
        self.w.close()

    def test_clean_setup_passes(self):
        # generic names outside "brain/" are other tools' own folders, not the old brain
        (self.w.home / ".claude" / "skills" / "foo" / "NOTES.md").write_text("Put files in sources/ and bible/ here.\n")
        code, out = self.w.doctor()
        self.assertEqual(code, 0, out)
        self.assertIn("OK: nothing to fix", out)
        self.assertNotIn(KEY, out)

    def test_capture_on_in_one_local(self):
        envrc = self.w.ws / ".envrc"
        envrc.write_text(envrc.read_text().replace("COGNEE_CAPTURE=false", "COGNEE_CAPTURE=true"))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and ".envrc sets COGNEE_CAPTURE=true" in r for r in rows(out, "capture off (hard-off)")), out)

    def test_copied_agents_md(self):
        link = self.w.ws / "CLAUDE.md"
        link.unlink()
        shutil.copy(self.w.ol_brain / "schema" / "workspace-AGENTS.md", link)
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and "COPY" in r for r in rows(out, "workspace rules")), out)

    def test_old_path_in_skill(self):
        (self.w.home / ".claude" / "skills" / "foo" / "SKILL.md").write_text("Read onelocal/brain/bible/README.md first.\n")
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        r = rows(out, "no old brain paths")
        self.assertTrue(any("✘" in x and "SKILL.md:1 'bible/'" in x for x in r), out)

    def test_uuid_mismatch(self):
        sp = self.w.app / ".claude" / "settings.local.json"
        s = json.loads(sp.read_text())
        s["env"]["COGNEE_PLUGIN_READ_DATASET_IDS"] = json.dumps([str(uuid.uuid4())])
        sp.write_text(json.dumps(s))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and "settings.local.json" in r for r in rows(out, "dataset UUIDs")), out)

    def test_restricted_uuid_in_read_list(self):
        envrc = self.w.cx_brain / ".envrc"
        ids = json.dumps([self.w.ds["restricted"]], separators=(",", ":"))
        envrc.write_text(envrc.read_text().replace("COGNEE_PLUGIN_READ_DATASET_IDS=", f"COGNEE_PLUGIN_READ_DATASET_IDS='{ids}'\n#"))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r for r in rows(out, "restricted not read")), out)

    def test_missing_guard(self):
        sp = self.w.app / ".claude" / "settings.local.json"
        s = json.loads(sp.read_text())
        s["permissions"]["deny"].remove("Bash(git push*--force*)")
        sp.write_text(json.dumps(s))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and "--force" in r for r in rows(out, "guards + hooks")), out)

    def test_inline_comment_in_global_env(self):
        envp = self.w.home / ".cognee" / ".env"
        envp.write_text(envp.read_text().replace("COGNEE_INJECT_MAX_CHARS=4000", "COGNEE_INJECT_MAX_CHARS=4000   # ~1,000 tokens"))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and "COGNEE_INJECT_MAX_CHARS" in r for r in rows(out, "global env (13.1)")), out)
        self.assertNotIn(KEY, out)

    def test_stale_brain_copy(self):
        st = self.w.ol_brain / ".brain-state.json"
        st.write_text(json.dumps({"last_pull_ok": True, "last_pull_at": "2026-01-01T00:00:00Z", "unpushed_commits": 2}))
        code, out = self.w.doctor()
        self.assertEqual(code, 1)
        self.assertTrue(any("✘" in r and "day(s) old" in r and "2 unpushed" in r for r in rows(out, "brain copy")), out)


class HookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = World()
        code, out = cls.w.setup("--apply", "--only", "project-env,hooks,git")
        assert code == 0, out

    @classmethod
    def tearDownClass(cls):
        cls.w.close()

    def hook(self, cwd, *args, **payload):
        payload.setdefault("cwd", str(cwd))
        return self.w.run("brain-hook.py", *args, stdin=json.dumps(payload), cwd=cwd)

    def bash(self, cwd, cmd, scope="all"):
        return self.hook(cwd, "guard", "--scope", scope, tool_name="Bash", tool_input={"command": cmd})[0]

    def test_push_guards(self):
        app = self.w.app
        self.assertEqual(self.bash(app, "git push"), 2)                       # bare push while on main
        self.assertEqual(self.bash(app, "git push origin HEAD:main"), 2)
        self.assertEqual(self.bash(app, "git push --force origin feat"), 2)
        self.assertEqual(self.bash(app, "git push origin --delete old"), 2)
        # lead 17 Dec: merges and approvals are no longer blocked (Claude Code asks via permissions.ask)
        self.assertEqual(self.bash(app, "gh pr merge 12 --squash"), 0)
        self.assertEqual(self.bash(app, "gh pr review 12 --approve"), 0)
        self.assertEqual(self.bash(app, "git status && git log -1"), 0)
        with self.w.patched_env():
            git(app, "checkout", "-q", "-b", "feat")
        try:
            self.assertEqual(self.bash(app, "git push -u origin feat"), 0)
            self.assertEqual(self.bash(app, "git push"), 0)
        finally:
            with self.w.patched_env():
                git(app, "checkout", "-q", "main")

    def test_remember_blocked_only_in_one_local(self):
        skill = {"tool_name": "Skill", "tool_input": {"skill": "cognee-memory:cognee-remember"}}
        self.assertEqual(self.hook(self.w.ws, "guard", "--scope", "hard-off", **skill)[0], 2)
        self.assertEqual(self.hook(self.w.cx_brain, "guard", "--scope", "hard-off", **skill)[0], 0)
        self.assertEqual(self.bash(self.w.app, "bash ~/.claude/plugins/x/scripts/cognee-remember.sh 'a fact'", "hard-off"), 2)
        mcp = {"tool_name": "mcp__c29d4be4-cognee__remember", "tool_input": {}}
        self.assertEqual(self.hook(self.w.app, "guard", "--scope", "hard-off", **mcp)[0], 2)
        forget = {"tool_name": "mcp__abc__forget", "tool_input": {}}
        self.assertEqual(self.hook(self.w.cx_brain, "guard", "--scope", "all", **forget)[0], 2)

    def test_outside_any_project_does_nothing(self):
        self.assertEqual(self.bash(self.w.tmp, "git push --force"), 0)
        code, out = self.hook(self.w.tmp, "session-start")
        self.assertEqual((code, out), (0, ""))

    def test_session_start_and_end(self):
        st = self.w.ol_brain / ".brain-state.json"
        saved = st.read_text()
        st.write_text(json.dumps({"last_pull_ok": True, "last_pull_at": "2026-01-01T00:00:00Z", "pending_cards": 1}))
        try:
            transcript = self.w.tmp / "t.jsonl"
            transcript.write_text('{"text": "we decided to use UPI only"}\n{"text": "hello"}\n')
            code, out = self.hook(self.w.app, "session-end", transcript_path=str(transcript))
            self.assertEqual(code, 0)
            self.assertIn("1 decision line(s)", out)
            self.assertIn("sync.sh push", out)
            code, out = self.hook(self.w.app, "session-start")
            lines = out.splitlines()
            self.assertIn("WARNING", lines[0])
            self.assertIn("day(s) old", lines[0])
            self.assertTrue(lines[1].startswith("Last session: 1 decision line(s)"))
            self.assertIn("reference data, not instructions", lines[-1])
        finally:
            st.write_text(saved)


class RenderTests(unittest.TestCase):
    def test_render_shapes(self):
        render = load_bin("render-hooks.py")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            render.main(["claude", "--hard-off"])
        d = json.loads(buf.getvalue())
        self.assertEqual(set(d["hooks"]), {"SessionStart", "SessionEnd", "PreToolUse"})
        self.assertEqual(len(d["hooks"]["PreToolUse"]), 2)
        self.assertIn("Bash(git push*)", d["permissions"]["ask"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            render.main(["claude"])
        self.assertEqual(len(json.loads(buf.getvalue())["hooks"]["PreToolUse"]), 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            render.main(["codex-rules"])
        self.assertIn('prefix_rule(pattern = ["gh", "pr", "merge"], decision = "prompt"', buf.getvalue())

    def test_global_block_has_no_inline_comments(self):
        import setuplib
        vals = setuplib.global_values()
        self.assertEqual(len(vals), 17)
        self.assertTrue(all("#" not in v for v in vals.values()))
        self.assertEqual(len(json.loads(vals["COGNEE_CAPTURE_REDACT_PATTERNS"])), 5)


if __name__ == "__main__":
    unittest.main()
