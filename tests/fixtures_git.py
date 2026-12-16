"""Throwaway git repos for the audit and decision-scan tests: brains from the real template, branches, merge
commits, direct pushes, unsigned and SSH-signed commits, bot commits, rewritten history, cards on branches,
plus a fake GitHub transport. Nothing here touches the network or the user's git config."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
BIN = TOOLS / "bin"

PEOPLE = {
    "lead": ("Lead Dev", "lead@proviyaa.com", "lead-login"),
    "founder": ("Founder", "founder@proviyaa.com", "founder-login"),
    "senior": ("Senior Dev", "senior@proviyaa.com", "senior-login"),
    "intern": ("Intern One", "intern@proviyaa.com", "intern-login"),
    "stranger": ("Station B", "station-b@proviyaa.com", "stranger-login"),
    "bot": ("proviyaa-brain-bot[bot]", "brain-bot@users.noreply.github.com", "proviyaa-brain-bot[bot]"),
}

MATRIX = """roles:
  lead-dev: { github: [lead-login], emails: [lead@proviyaa.com] }
  founder: { github: [founder-login], emails: [founder@proviyaa.com] }
  senior-dev: { github: [senior-login], emails: [senior@proviyaa.com] }
  intern: { github: [intern-login], emails: [intern@proviyaa.com] }
bots:
  github: ["proviyaa-brain-bot[bot]"]
  emails: [brain-bot@users.noreply.github.com]
"""


def load_bin(name: str):
    """Import a bin/ script (decision-scan.py has a dash) as a module."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), BIN / name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def isolate_git(tmp: Path) -> None:
    """No global or system git config (the user's signing settings must not leak into tests)."""
    empty = tmp / "gitconfig"
    empty.write_text("[init]\n\tdefaultBranch = main\n")
    os.environ["GIT_CONFIG_GLOBAL"] = str(empty)
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    who("lead")


def who(person: str) -> None:
    name, email, _ = PEOPLE[person]
    for k in ("AUTHOR", "COMMITTER"):
        os.environ[f"GIT_{k}_NAME"] = name
        os.environ[f"GIT_{k}_EMAIL"] = email


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def make_brain(parent: Path, slug: str, prefix: str, matrix: Path) -> Path:
    target = parent / f"{slug}-brain"
    env = {**os.environ, "BRAIN_ACCESS_MATRIX": str(matrix)}
    subprocess.run(["bash", str(BIN / "new-brain.sh"), slug, prefix, slug.title(), str(target)], env=env,
                   capture_output=True, check=True)
    return target


def make_subdir_brain(parent: Path, slug: str, prefix: str, matrix: Path, subdir: str = "brain") -> Path:
    """A code repo whose brain lives in a sub-folder (the ContechOS shape: <repo>/brain), plus an inbox branch."""
    brain = make_brain(parent, slug, prefix, matrix)
    repo = parent / f"{slug}-app"
    (repo / subdir).parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(brain), str(repo / subdir))
    shutil.rmtree(repo / subdir / ".git")
    (repo / "src").mkdir()
    (repo / "src" / "app.ts").write_text("export const app = 1;\n")
    (repo / "AGENTS.md").write_text(f"# {slug} app\n\n## Brain Contract v1\n1. READ ORDER: ...\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "app with its brain in a sub-folder")
    git(repo, "branch", "inbox")
    return repo


def make_code_repo(parent: Path, name: str) -> Path:
    repo = parent / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text(f"# {name}\n")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
    return repo


def commit(repo: Path, files: dict[str, str | None], msg: str, person: str = "lead", branch: str = "main",
           sign_key: Path | None = None, base: str = "main") -> str:
    """Commit files (None deletes) on a branch, creating it from base when missing."""
    who(person)
    if subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                      capture_output=True).returncode != 0:
        git(repo, "checkout", "-q", "-b", branch, base)
    else:
        git(repo, "checkout", "-q", branch)
    for rel, text in files.items():
        p = repo / rel
        if text is None:
            git(repo, "rm", "-q", rel)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        git(repo, "add", rel)
    sign = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={sign_key}", "commit", "-S"] if sign_key else \
        ["-c", "commit.gpgsign=false", "commit"]
    git(repo, *sign, "-q", "--allow-empty", "-m", msg)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    who("lead")
    return sha


def append_log(repo: Path, line: str, branch: str = "main", **kw) -> str:
    """Append a line to the month's log file (a change check.py always accepts)."""
    name = sorted((repo / "log").glob("*.md"))[0].name
    exists = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                            capture_output=True).returncode == 0
    text = git(repo, "show", f"{branch if exists else kw.get('base', 'main')}:log/{name}")
    return commit(repo, {f"log/{name}": text + f"\n- {line}\n"}, line, branch=branch, **kw)


def merge_pr(repo: Path, branch: str, number: int, person: str = "lead") -> str:
    """A GitHub-style merge commit on main."""
    who(person)
    git(repo, "checkout", "-q", "main")
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "-m",
        f"Merge pull request #{number} from proviyaa/{branch}", branch)
    who("lead")
    return git(repo, "rev-parse", "HEAD")


def ssh_key(tmp: Path, email: str) -> tuple[Path, str]:
    key = tmp / f"key-{email.split('@')[0]}"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", email, "-f", str(key)],
                   check=True, capture_output=True, stdin=subprocess.DEVNULL)
    pub = (key.with_suffix(".pub") if key.with_suffix(".pub").exists() else Path(str(key) + ".pub")).read_text().strip()
    return key, f"{email} {pub}"


ULIDS = ["01JFA1B2C3D4E5F6G7H8J9K1M2", "01JFB2C3D4E5F6G7H8J9K1M2N3", "01JFC3D4E5F6G7H8J9K1M2N3P4",
         "01JFD4E5F6G7H8J9K1M2N3P4Q5", "01JFE5F6G7H8J9K1M2N3P4Q5R6", "01JFF6G7H8J9K1M2N3P4Q5R6S7",
         "01JFG7H8J9K1M2N3P4Q5R6S7T8", "01JFH8J9K1M2N3P4Q5R6S7T8V9"]


def card(ulid: str, title: str, project: str = "demo", stamp: str = "2026-12-16T0502Z", tool: str = "codex",
         **over) -> tuple[str, str]:
    """(file name, text) of a valid card; any field can be overridden."""
    f = {"id": "new", "kind": "decision", "title": title, "decider": "lead-dev", "proposed_by": "lead-dev@m1",
         "lane": "development", "access": "team", "project": project, "scope": "project",
         "supersedes": [], "affects": [], "tool": tool, "session": "",
         "decided_at": f"{stamp[:13]}:{stamp[13:15]}:00Z"}
    decision = over.pop("decision", f"{title}.")
    why = over.pop("why", "Because it keeps things simple.")
    f.update(over)
    lines = ["---"]
    for k, v in f.items():
        if isinstance(v, list):
            lines.append(f"{k}: [{', '.join(v)}]")
        elif v == "":
            lines.append(f'{k}: ""')
        else:
            lines.append(f"{k}: {v}")
    lines += ["---", "## Decision", decision, "", "## Why", why, "", "## Rejected", "Nothing else.", ""]
    return f"{stamp}_{tool}_{ulid}.md", "\n".join(lines)


def decision(did: str, title: str, lane: str = "development", body: str = "", **over) -> str:
    meta = {"id": did, "title": title, "status": "accepted", "lane": lane, "access": "team", "scope": "project",
            "decider": "lead-dev", "confirmed_by": "lead-dev (PR review)", "decided_at": '"2026-12-01T05:00:00Z"',
            "valid_from": "2026-12-01", "valid_to": "null", "supersedes": "[]", "superseded_by": "null",
            "affects": "[]", "aliases": "[]"}
    meta.update(over)
    head = "\n".join(f"{k}: {v}" for k, v in meta.items())
    return f"---\n{head}\n---\n# {did}: {title}\n\n## Decision\n{body or title}\n"


def regen(repo: Path, branch: str = "main", person: str = "lead") -> str | None:
    """Run check.py on a checkout and commit the regenerated indexes (as a person would before a PR)."""
    git(repo, "checkout", "-q", branch)
    r = subprocess.run(["python3", str(BIN / "check.py"), "--root", str(repo), "--quiet"], capture_output=True, text=True)
    if r.returncode != 0:
        git(repo, "checkout", "-q", "main")
        raise RuntimeError(r.stdout + r.stderr)
    changed = git(repo, "status", "--porcelain")
    sha = None
    if changed:
        who(person)
        git(repo, "add", "-A")
        git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "regenerate indexes")
        sha = git(repo, "rev-parse", "HEAD")
        who("lead")
    git(repo, "checkout", "-q", "main")
    return sha


class Workspace:
    """A temp folder with a runner config, an access matrix, allowed_signers and brains."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="brain-test-"))
        isolate_git(self.tmp)
        self.matrix = self.tmp / "access-matrix.yaml"
        self.matrix.write_text(MATRIX)
        self.signers = self.tmp / "allowed_signers"
        self.signers.write_text("")
        self.repos: list[dict] = []

    def add(self, entry: dict) -> None:
        self.repos.append(entry)

    def config(self) -> Path:
        lines = ["allowed_signers: allowed_signers", "access_matrix: access-matrix.yaml", "state_dir: state",
                 "out_dir: out", "runner_repo: lead/brain-runner", "repos:"]
        for r in self.repos:
            lines.append(f"  - name: {r['name']}")
            for k, v in r.items():
                if k != "name":
                    lines.append(f"    {k}: {str(v).lower() if isinstance(v, bool) else v}")
        p = self.tmp / "repos.yaml"
        p.write_text("\n".join(lines) + "\n")
        return p

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class FakeTransport:
    """Routes (METHOD, path regex) to canned JSON; records every call. Unknown routes answer 404."""

    def __init__(self, routes: list[tuple[str, str, object]] | None = None):
        self.routes = list(routes or [])
        self.calls: list[tuple[str, str, dict | None, dict]] = []

    def add(self, method: str, pattern: str, response, status: int = 200, headers: dict | None = None):
        self.routes.insert(0, (method, pattern, (status, headers or {}, response)))

    def __call__(self, method, url, headers, body):
        path = re.sub(r"^https://api\.github\.com", "", url)
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload, headers))
        for m, pat, resp in self.routes:
            if m == method and re.fullmatch(pat, path.split("?")[0]):
                status, rh, data = resp if isinstance(resp, tuple) else (200, {}, resp)
                if callable(data):
                    data = data(path, payload)
                return status, rh, json.dumps(data).encode() if data is not None else b""
        return 404, {}, b'{"message": "Not Found"}'
