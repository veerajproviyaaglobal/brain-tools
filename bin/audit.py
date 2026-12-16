#!/usr/bin/env python3
"""audit.py: the runner's audit job for every brain repo (plan 3.1 control 2, 3.4, 7.8 rule 2, 14.9, 15.1, 15.3).

GitHub cannot protect `main` on these personal Free accounts, so this job DETECTS a bad push or merge after it
happens, keeps it out of Cognee (held.json, which brain-sync skips) and makes it easy to undo.

  audit.py run    --config repos.yaml [--offline] [--repo NAME] [--json OUT] [--md OUT] [--issue] [--dry-run]
  audit.py held   --config repos.yaml                     list held commits
  audit.py clear  --config repos.yaml <sha> [--by WHO] [--note TEXT]     the lead clears a held commit
  audit.py revert --config repos.yaml --repo NAME <sha> [--yes] [--offline]
                  prepares a revert PR on bot/revert-<sha> (NEEDS LEAD'S YES: without --yes it only prints the plan;
                  it never pushes to main)

For every new commit on main since the watermark it checks:
  (a) it arrived through a merged PR            (b) a code owner of the touched paths approved, not the last pusher
  (c) check.py and gitleaks pass on it          (d) signed by a key in allowed_signers, known author (Q11: warn only)
  (e) the bot wrote only to inbox and bot/*; only the bot writes inbox
  (f) a BRAND-WIDE decision has its own review comment `approve BRAND-WIDE <ULID>`
  (g) main was not rewritten (old watermark and the nightly mirror are still in main's history)
--offline uses only the local clones (PR heuristics from merge messages; reviews and comments not checked).
Online adds PR, review and comment data through ghapi (token env per repo in repos.yaml).
A brain in a sub-folder of a code repo (ContechOS: brain/) sets `subdir: brain` on its repos.yaml entry: only
commits touching that folder are audited, checks run on that folder's tree, paths are brain-relative.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN.parent / "lib"))
sys.path.insert(0, str(BIN))

import codeowners  # noqa: E402
from brainlib import IST, SCHEMA_DIR, git, glob_to_re, load_yaml, split_frontmatter, utc_iso, utc_now  # noqa: E402
from ghapi import GitHub  # noqa: E402

HOLD, WARN = "hold", "warn"
DEFAULT_BOT = {"name": "proviyaa-brain-bot[bot]", "email": "brain-bot@users.noreply.github.com"}


# ================================================================ config ===
def load_config(path: str | Path) -> dict:
    """repos.yaml in brain-runner. Relative paths are relative to that file."""
    p = Path(path).resolve()
    data = load_yaml(p) or {}
    base = p.parent

    def rp(x):
        return (base / str(x)).resolve() if x else None

    repos = []
    for r in data.get("repos") or []:
        repos.append({
            "name": r["name"],
            "github": r.get("github"),
            "path": rp(r.get("path")),
            "prefix": r.get("prefix", ""),
            "subdir": str(r.get("subdir") or "").strip("/"),  # brain in a sub-folder of the repo, e.g. brain
            "kind": r.get("kind", "brain"),          # brain | org | restricted | code
            "restricted": bool(r.get("restricted", r.get("kind") == "restricted")),
            "token_env": r.get("token_env", "GITHUB_TOKEN"),
            "bot_token_env": r.get("bot_token_env"),  # writes for this repo (another account needs its own App token)
            "mirror": rp(r.get("mirror")),
            "brain": r.get("brain"),                 # code repos: which project brain their cards belong to
            "project": r.get("project"),
            "sessions_dataset": r.get("sessions_dataset"),
        })
    matrix_path = rp(data.get("access_matrix"))
    return {
        "path": p,
        "allowed_signers": rp(data.get("allowed_signers")),
        "matrix_path": matrix_path,
        "matrix": (load_yaml(matrix_path) if matrix_path else None) or {},
        "state_dir": rp(data.get("state_dir") or "state"),
        "out_dir": rp(data.get("out_dir") or "out"),
        "runner_repo": data.get("runner_repo"),
        "bot_token_env": data.get("bot_token_env", "BRAIN_BOT_TOKEN"),
        "bot": {**DEFAULT_BOT, **(data.get("bot") or {})},
        "repos": repos,
    }


def repo_by_name(cfg: dict, name: str) -> dict:
    for r in cfg["repos"]:
        if r["name"] == name:
            return r
    raise SystemExit(f"repo {name!r} is not in {cfg['path']}")


class People:
    """access-matrix.yaml: roles -> GitHub logins and commit emails; bots never count as people."""

    def __init__(self, matrix: dict):
        roles = matrix.get("roles") or {}
        self.role_logins = {r: [x.lower() for x in (v or {}).get("github", [])] for r, v in roles.items()}
        self.email_role = {e.lower(): r for r, v in roles.items() for e in (v or {}).get("emails", [])}
        bots = matrix.get("bots") or {}
        self.bot_logins = {x.lower() for x in bots.get("github", [])}
        self.bot_emails = {x.lower() for x in bots.get("emails", [])}

    def logins(self, role: str) -> set[str]:
        return set(self.role_logins.get(role, []))

    def role_of(self, login: str | None) -> str | None:
        login = (login or "").lower()
        return next((r for r, ls in self.role_logins.items() if login in ls), None)

    def is_bot(self, login: str | None = None, email: str | None = None, name: str | None = None) -> bool:
        login, email, name = (login or "").lower(), (email or "").lower(), (name or "").lower()
        return (login in self.bot_logins or login.endswith("[bot]") or email in self.bot_emails
                or name.endswith("[bot]") or (bool(name) and name in self.bot_logins))

    def known(self, login: str | None, email: str | None) -> bool:
        email = (email or "").lower()
        login = (login or "").lower() or login_from_email(email)
        return bool(email in self.email_role or self.role_of(login) or self.is_bot(login, email))


def login_from_email(email: str) -> str:
    m = re.match(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$", (email or "").lower())
    return m.group(1) if m else ""


# =================================================================== git ===
def heads(clone: Path) -> dict[str, str]:
    """Branch name -> sha. Remote-tracking (origin/*) wins over a local branch of the same name."""
    out: dict[str, str] = {}
    raw = git(clone, "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/heads", "refs/remotes/origin")
    for line in sorted(raw.splitlines(), key=lambda s: s.startswith("refs/remotes/")):
        ref, sha = line.split("\0")
        name = ref.split("/", 3)[3] if ref.startswith("refs/remotes/") else ref[len("refs/heads/"):]
        if name != "HEAD":
            out[name] = sha
    return out


def is_ancestor(clone: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor", a, b],
                          capture_output=True).returncode == 0


def exists(clone: Path, sha: str) -> bool:
    return subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


def commit_info(clone: Path, sha: str) -> dict:
    f = git(clone, "show", "-s", "--format=%H%x1f%P%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s%x1f%cI", sha).rstrip("\n").split("\x1f")
    return {"sha": f[0], "parents": f[1].split(), "author": f[2], "email": f[3], "committer": f[4],
            "committer_email": f[5], "subject": f[6], "date": f[7]}


def touched(clone: Path, sha: str, parents: list[str]) -> list[str]:
    if parents:
        out = git(clone, "diff", "--name-only", "--no-renames", parents[0], sha)
    else:
        out = git(clone, "show", "--name-only", "--format=", sha)
    return [x for x in out.splitlines() if x]


def at(subdir: str, rel: str) -> str:
    """A brain path as a repo path: subdir '' means the brain is the repo root."""
    return f"{subdir}/{rel}" if subdir else rel


def show(clone: Path, ref: str, path: str) -> str | None:
    r = subprocess.run(["git", "-C", str(clone), "show", f"{ref}:{path}"], capture_output=True)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def materialize(clone: Path, ref: str, dest: Path, subdir: str = "") -> Path:
    """The brain's tree at ref (only the sub-folder, at the root of dest, when the brain lives in one)."""
    tree = f"{ref}:{subdir}" if subdir else ref
    data = subprocess.run(["git", "-C", str(clone), "archive", tree], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        try:
            t.extractall(dest, filter="data")
        except TypeError:  # Python < 3.10.12
            t.extractall(dest)  # noqa: S202 (our own git archive)
    return dest


def signature(clone: Path, sha: str, allowed: Path | None) -> tuple[str, str]:
    """(%G?, signer). G = good signature by a key in allowed_signers; N = unsigned."""
    cfg = ["-c", f"gpg.ssh.allowedSignersFile={allowed}"] if allowed and allowed.exists() else []
    r = subprocess.run(["git", *cfg, "-C", str(clone), "log", "-1", "--format=%G?%x1f%GS", sha],
                       capture_output=True, text=True)
    parts = (r.stdout.strip() or "E\x1f").split("\x1f")
    return parts[0] or "E", parts[1] if len(parts) > 1 else ""


def commit_on_branch(clone: Path, branch: str, base: str, files: dict[str, str | None], message: str,
                     bot: dict) -> str:
    """One commit on a local bot branch, by plumbing (no checkout, the clone's work tree is untouched)."""
    if not (branch == "inbox" or branch.startswith("bot/")):
        raise ValueError(f"the bot writes only to inbox and bot/* branches, not {branch}")
    with tempfile.TemporaryDirectory() as td:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(td) / "index"),
               "GIT_AUTHOR_NAME": bot["name"], "GIT_AUTHOR_EMAIL": bot["email"],
               "GIT_COMMITTER_NAME": bot["name"], "GIT_COMMITTER_EMAIL": bot["email"]}

        def run(*args, inp=None):
            return subprocess.run(["git", "-C", str(clone), *args], input=inp, capture_output=True, env=env,
                                  check=True).stdout.decode().strip()
        run("read-tree", base)
        for path, text in sorted(files.items()):
            if text is None:
                run("update-index", "--force-remove", path)
            else:
                blob = run("hash-object", "-w", "--stdin", inp=text.encode("utf-8"))
                run("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
        tree = run("write-tree")
        sha = run("-c", "commit.gpgsign=false", "commit-tree", tree, "-p", base, "-m", message)
        run("update-ref", f"refs/heads/{branch}", sha)
        return sha


# =============================================================== codeowners ===
def owner_rules(text: str) -> list[tuple[str, set[str]]]:
    rules = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        pat, *owners = line.split()
        rules.append((pat, {o.lstrip("@").lower() for o in owners}))
    return rules


def owners_for(rules: list[tuple[str, set[str]]], path: str) -> set[str]:
    """GitHub CODEOWNERS semantics for the patterns codeowners.py writes: the last match wins."""
    found: set[str] = set()
    for pat, owners in rules:
        anchored = pat.startswith("/")
        p = pat.lstrip("/")
        if p.endswith("/"):
            p += "**"
        rx = glob_to_re(p if anchored or "/" in p.rstrip("*") else "**/" + p)
        if pat == "*" or rx.match(path):
            found = owners
    return found


# ================================================================== audit ===
@dataclass
class Flag:
    repo: str
    sha: str
    kind: str
    severity: str
    detail: str
    pr: int | None = None
    at: str = field(default_factory=utc_iso)


class RepoAudit:
    def __init__(self, cfg: dict, repo: dict, people: People, gh: GitHub | None):
        self.cfg, self.repo, self.people, self.gh = cfg, repo, people, gh
        self.clone: Path = repo["path"]
        self.subdir: str = repo.get("subdir", "")
        # a brain in a sub-folder of a code repo: audit only the commits that touch that folder
        self.limit = ["--full-history", "--", self.subdir] if self.subdir else []
        self.flags: list[Flag] = []

    def flag(self, sha, kind, severity, detail, pr=None):
        self.flags.append(Flag(self.repo["name"], sha, kind, severity, detail, pr))

    # ------------------------------------------------------------ run ---
    def run(self, state: dict) -> dict:
        hs = heads(self.clone)
        main = hs.get("main")
        if not main:
            raise RuntimeError(f"{self.repo['name']}: no main branch in {self.clone}")
        new_state = {"main": main, "branches": dict(state.get("branches") or {})}
        wm = state.get("main")
        lost = bool(wm) and not exists(self.clone, wm)
        if lost:
            self.flag(main, "force-push", HOLD, f"old main {wm[:12]} no longer exists: history was rewritten. "
                      "Restore from the nightly mirror (NEEDS LEAD'S YES); audit re-baselined at the new main")
        elif wm and not is_ancestor(self.clone, wm, main):
            self.flag(main, "force-push", HOLD, f"old main {wm[:12]} is not in main's history: history was "
                      "rewritten. Restore from the nightly mirror (NEEDS LEAD'S YES)")
            wm = git(self.clone, "merge-base", wm, main, check=False).strip() or None
            lost = wm is None   # no shared history at all: re-baseline
        self.check_mirror(main)
        audited = 0
        if state.get("main") is None or lost:
            note = "baseline set (earlier history is not audited)"
        else:
            rng = [f"{wm}..{main}"] if wm else [main]
            landings = git(self.clone, "rev-list", "--first-parent", "--reverse", *rng, *self.limit).split()
            for sha in landings:
                self.audit_landing(sha)
            every = git(self.clone, "rev-list", "--reverse", *rng, *self.limit).split()
            for sha in every:
                self.audit_identity(sha)
            audited = len(every)
            note = f"{len(landings)} landing(s), {audited} commit(s)"
        self.audit_branches(hs, main, new_state["branches"])
        return {"state": new_state, "audited": audited, "note": note, "from": state.get("main"), "to": main}

    def check_mirror(self, main: str) -> None:
        mirror = self.repo.get("mirror")
        if not mirror or not Path(mirror).exists():
            return
        try:
            msha = git(Path(mirror), "rev-parse", "main").strip()
        except RuntimeError:
            return
        if not exists(self.clone, msha) or not is_ancestor(self.clone, msha, main):
            if not any(f.kind == "force-push" for f in self.flags):
                self.flag(main, "force-push", HOLD, f"the nightly mirror's main {msha[:12]} is not in main's "
                          f"history: restore from {mirror} (NEEDS LEAD'S YES)")

    # -------------------------------------------------------- landings ---
    def find_pr(self, info: dict) -> dict | None:
        """The merged PR this first-parent commit came from. Online: GitHub's answer only (a message can lie)."""
        if self.gh and self.repo.get("github"):
            for p in self.gh.commit_pulls(self.repo["github"], info["sha"]):
                if p.get("merged_at") and (p.get("base") or {}).get("ref") == "main":
                    return {"number": p["number"], "head_ref": p["head"]["ref"], "head_sha": p["head"]["sha"],
                            "online": True}
            return None
        m = re.match(r"^Merge pull request #(\d+) from [^/\s]+/(\S+)", info["subject"])
        if m and len(info["parents"]) == 2:
            return {"number": int(m.group(1)), "head_ref": m.group(2), "head_sha": info["parents"][1], "online": False}
        m = re.search(r"\(#(\d+)\)\s*$", info["subject"])
        if m:
            return {"number": int(m.group(1)), "head_ref": None, "head_sha": info["sha"], "online": False}
        return None

    def audit_landing(self, sha: str) -> None:
        info = commit_info(self.clone, sha)
        paths = touched(self.clone, sha, info["parents"])
        if self.subdir:   # brain-relative, like the materialized tree, lanes and CODEOWNERS
            pre = self.subdir + "/"
            paths = [p[len(pre):] for p in paths if p.startswith(pre)]
        pr = self.find_pr(info)
        is_bot = self.people.is_bot(email=info["email"], name=info["author"])
        if pr is None:
            if is_bot:
                self.flag(sha, "bot-outside-lanes", HOLD, "the bot pushed straight to main (it may write only "
                          "inbox and bot/* branches)")
            else:
                self.flag(sha, "direct-push", HOLD, f"not from a merged PR: pushed straight to main by "
                          f"{info['author']} <{info['email']}> ('{info['subject'][:60]}')")
        with tempfile.TemporaryDirectory() as td:
            tree = materialize(self.clone, sha, Path(td) / "tree", self.subdir)
            if self.repo["kind"] != "code":
                self.run_checks(sha, tree, pr)
            brand = self.brand_wide_added(tree, info["parents"][0] if info["parents"] else None, paths)
            if pr and pr["online"]:
                self.review_checks(sha, pr, paths, tree, brand)
            elif pr:
                self.flag(sha, "review-not-checked", WARN, f"PR #{pr['number']}: offline run, approvals not checked",
                          pr["number"])
                for ulid, _role in brand:
                    self.flag(sha, "brand-wide-unapproved", HOLD, f"BRAND-WIDE card {ulid} merged; offline run "
                              "cannot see the `approve BRAND-WIDE` review comment: held until checked", pr["number"])
            else:
                for ulid, _role in brand:
                    self.flag(sha, "brand-wide-unapproved", HOLD, f"BRAND-WIDE card {ulid} reached main without "
                              f"a PR, so without the separate `approve BRAND-WIDE {ulid}` review comment")

    def run_checks(self, sha: str, tree: Path, pr: dict | None) -> None:
        r = subprocess.run([sys.executable, str(BIN / "check.py"), "--root", str(tree), "--no-write", "--quiet"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            errs = [ln.strip() for ln in (r.stdout + r.stderr).splitlines() if ln.strip().startswith(("error", "FAILED", "not inside"))]
            self.flag(sha, "check-failed", HOLD, "check.py failed: " + "; ".join(errs[:4])[:400],
                      pr and pr["number"])
        leaks = shutil.which("gitleaks")
        if not leaks:
            self.flag(sha, "gitleaks-not-run", WARN, "gitleaks binary not found on the runner: secret scan not run")
            return
        g = subprocess.run([leaks, "dir", "--redact", "--no-banner", "--exit-code", "1",
                            "--config", str(SCHEMA_DIR / "gitleaks.toml"), str(tree)], capture_output=True, text=True)
        if g.returncode == 1:
            self.flag(sha, "gitleaks-failed", HOLD, "gitleaks found a possible secret (run it locally; output redacted)",
                      pr and pr["number"])
        elif g.returncode != 0:
            self.flag(sha, "gitleaks-not-run", WARN, f"gitleaks exited {g.returncode}: scan did not complete")

    def brand_wide_added(self, tree: Path, parent: str | None, paths: list[str]) -> list[tuple[str, str]]:
        """(ULID, decider role) of each BRAND-WIDE decision file added or changed by this landing."""
        out = []
        for rel in paths:
            if not re.match(r"^decisions/D-[A-Z]+-\d+\.md$", rel) or not (tree / rel).exists():
                continue
            meta, _ = split_frontmatter((tree / rel).read_text(encoding="utf-8"))
            if not meta or not meta.get("brand_wide"):
                continue
            before = show(self.clone, parent, at(self.subdir, rel)) if parent else None
            if before and (split_frontmatter(before)[0] or {}).get("brand_wide"):
                continue  # already brand-wide before this landing (e.g. only marked superseded)
            aliases = meta.get("aliases") or []
            ulid = next((str(a) for a in aliases if not str(a).startswith("OD-")), meta.get("id"))
            out.append((ulid, str(meta.get("decider") or "")))
        return out

    def review_checks(self, sha: str, pr: dict, paths: list[str], tree: Path, brand: list[tuple[str, str]]) -> None:
        gh, ghrepo, n = self.gh, self.repo["github"], pr["number"]
        head = gh.get_commit(ghrepo, pr["head_sha"])
        last_pusher = ((head.get("author") or {}).get("login") or (head.get("committer") or {}).get("login") or "").lower()
        latest: dict[str, dict] = {}
        for rv in gh.pr_reviews(ghrepo, n):
            login = ((rv.get("user") or {}).get("login") or "").lower()
            if rv.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = rv
        approvers = {lg: rv for lg, rv in latest.items() if rv.get("state") == "APPROVED"}
        why_not: dict[str, str] = {}
        valid: set[str] = set()
        for lg, rv in approvers.items():
            if self.people.is_bot(lg):
                why_not[lg] = "a bot"
            elif lg == last_pusher:
                why_not[lg] = "the last pusher"
            elif self.people.role_of(lg) == "intern":
                why_not[lg] = "an intern (not a code owner)"
            elif rv.get("commit_id") and rv["commit_id"] != pr["head_sha"]:
                why_not[lg] = "approved before the last push (stale)"
            else:
                valid.add(lg)
        m = re.match(r"^bot/confirm-(.+)$", pr.get("head_ref") or "")
        if m:  # a "Decisions to confirm" PR: the decider (or the deputy for lead-dev) approves (plan 7.4)
            role = m.group(1)
            allowed = self.people.logins(role)
            if role == "lead-dev":
                lanes = load_yaml(tree / "schema" / "lanes.yaml") or {}
                allowed |= self.people.logins(lanes.get("deputy") or "senior-dev")
            uncovered = [] if valid & allowed else paths or ["(decisions)"]
            owner_note = f"the decider ({role}) or deputy"
        else:
            try:
                rules = owner_rules(codeowners.render(tree, self.cfg["matrix"]))
            except Exception:  # noqa: BLE001 (no lanes.yaml in this tree: lead dev owns everything)
                rules = [("*", self.people.logins("lead-dev"))]
            uncovered = [p for p in paths if not (owners_for(rules, p) & valid)]
            owner_note = "a code owner of"
        if uncovered:
            reasons = ", ".join(f"{lg} ({why_not.get(lg, 'not a code owner of these paths')})" for lg in approvers) or "nobody"
            kind = "self-approval" if last_pusher in approvers and not valid else "no-codeowner-approval"
            self.flag(sha, kind, HOLD, f"PR #{n}: needs an approval from {owner_note} "
                      f"{', '.join(uncovered[:5])}; approved by: {reasons}; last pusher: {last_pusher or '?'}", n)
        if brand:
            texts = [((rv.get("user") or {}).get("login", "").lower(), rv.get("body") or "") for rv in gh.pr_reviews(ghrepo, n)]
            texts += [((c.get("user") or {}).get("login", "").lower(), c.get("body") or "")
                      for c in gh.issue_comments(ghrepo, n) + gh.pr_review_comments(ghrepo, n)]
            for ulid, role in brand:
                ok = any(re.search(rf"(?im)^\s*approve BRAND-WIDE {re.escape(ulid)}\s*$", body)
                         and lg != last_pusher and not self.people.is_bot(lg) and (lg in self.people.logins(role) or not role)
                         for lg, body in texts)
                if not ok:
                    self.flag(sha, "brand-wide-unapproved", HOLD, f"PR #{n}: BRAND-WIDE card {ulid} was merged without "
                              f"a separate review comment `approve BRAND-WIDE {ulid}` by the {role or 'decider'}", n)

    # ------------------------------------------------------- identity ---
    def audit_identity(self, sha: str) -> None:
        info = commit_info(self.clone, sha)
        status, signer = signature(self.clone, sha, self.cfg.get("allowed_signers"))
        if status != "G" and self.gh and self.repo.get("github"):
            c = self.gh.get_commit(self.repo["github"], sha)
            ver = (c.get("commit") or {}).get("verification") or {}
            if ver.get("verified") and ((c.get("committer") or {}).get("login") == "web-flow"):
                status = "G"  # merge made in GitHub's web UI, signed by GitHub
        if status == "N":
            self.flag(sha, "unsigned", WARN, f"unsigned commit by {info['author']} <{info['email']}> (Q11: flagged, not blocked)")
        elif status != "G":
            self.flag(sha, "unknown-signer", WARN, f"signature not by a key in allowed_signers ({status} {signer})".strip())
        if not self.people.known(None, info["email"]) and not self.people.is_bot(email=info["email"], name=info["author"]):
            self.flag(sha, "unknown-author", WARN, f"author {info['author']} <{info['email']}> is not in access-matrix.yaml")

    # ------------------------------------------------------- branches ---
    def audit_branches(self, hs: dict, main: str, seen: dict) -> None:
        for name, tip in sorted(hs.items()):
            if name == "main" or name.startswith("bot/"):
                seen[name] = tip
                continue
            old = seen.get(name)
            rng = [f"{old}..{tip}"] if old and exists(self.clone, old) and is_ancestor(self.clone, old, tip) else [tip]
            for sha in git(self.clone, "rev-list", *rng, "--not", main).split():
                info = commit_info(self.clone, sha)
                bot = self.people.is_bot(email=info["email"], name=info["author"])
                if name == "inbox" and not bot:
                    self.flag(sha, "non-bot-on-inbox", HOLD, f"{info['author']} <{info['email']}> wrote to the inbox "
                              "branch (only the bot writes there)")
                elif name != "inbox" and bot:
                    self.flag(sha, "bot-outside-lanes", HOLD, f"the bot committed on branch {name} (it may write "
                              "only inbox and bot/*)")
            seen[name] = tip


# ============================================================ state files ===
def read_json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def held_path(cfg: dict) -> Path:
    return cfg["state_dir"] / "held.json"


def load_held(cfg: dict) -> dict:
    data = read_json(held_path(cfg), {})
    data.setdefault("version", 1)
    data.setdefault("held", {})
    data.setdefault("cleared", {})
    return data


def update_held(held: dict, flags: list[Flag]) -> list[str]:
    added = []
    for f in flags:
        if f.severity != HOLD or f.sha in held["cleared"]:
            continue
        entry = held["held"].setdefault(f.sha, {"repo": f.repo, "since": f.at, "flags": [], "details": []})
        if f.kind not in entry["flags"]:
            entry["flags"].append(f.kind)
            entry["details"].append(f.detail)
            added.append(f.sha)
    return added


def is_held(cfg: dict, sha: str) -> bool:
    """For brain-sync: skip a commit while it is held."""
    return sha in load_held(cfg)["held"]


# ================================================================ output ===
def render_md(results: dict, flags: list[Flag], held: dict, mode: str) -> str:
    now = utc_now().astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
    lines = [f"## Audit ({mode}, {now})", "",
             "| Repo | Audited | Held flags | Warnings | Range |", "|---|---|---|---|---|"]
    for name, r in results.items():
        h = sum(1 for f in flags if f.repo == name and f.severity == HOLD)
        w = sum(1 for f in flags if f.repo == name and f.severity == WARN)
        rng = f"{(r.get('from') or 'baseline')[:7]}..{(r.get('to') or '')[:7]}"
        lines.append(f"| {name} | {r.get('note', r.get('error', ''))} | {h} | {w} | {rng} |")
    hold = [f for f in flags if f.severity == HOLD]
    warn = [f for f in flags if f.severity == WARN]
    if hold:
        lines += ["", "### Flags (held out of Cognee until the lead clears them)", "",
                  "| Repo | Commit | Kind | Detail |", "|---|---|---|---|"]
        lines += [f"| {f.repo} | `{f.sha[:10]}` | {f.kind} | {f.detail.replace('|', '/')} |" for f in hold]
        lines += ["", "Lead: `audit.py clear <sha>` after checking, or `audit.py revert --repo R <sha> --yes` "
                  "for a revert PR (NEEDS LEAD'S YES)."]
    if warn:
        lines += ["", "### Warnings (not held)", "", "| Repo | Commit | Kind | Detail |", "|---|---|---|---|"]
        lines += [f"| {f.repo} | `{f.sha[:10]}` | {f.kind} | {f.detail.replace('|', '/')} |" for f in warn]
    lines += ["", f"Held commits now: {len(held['held'])}."]
    if not flags:
        lines += ["", "No flags."]
    return "\n".join(lines) + "\n"


# ================================================================ commands ===
def cmd_run(a) -> int:
    cfg = load_config(a.config)
    people = People(cfg["matrix"])
    state_file = cfg["state_dir"] / "audit-state.json"
    state = read_json(state_file, {})
    held = load_held(cfg)
    results, flags = {}, []
    for repo in cfg["repos"]:
        if repo["kind"] == "code" or (a.repo and repo["name"] not in a.repo):
            continue
        gh = None if a.offline or not repo.get("github") else GitHub(repo["token_env"])
        ra = RepoAudit(cfg, repo, people, gh)
        try:
            res = ra.run(state.get(repo["name"], {}))
        except Exception as e:  # noqa: BLE001 (one broken repo must not hide the others)
            results[repo["name"]] = {"error": f"audit failed: {str(e)[:200]}"}
            flags.append(Flag(repo["name"], "-", "audit-error", WARN, str(e)[:300]))
            continue
        flags += ra.flags
        results[repo["name"]] = {k: v for k, v in res.items() if k != "state"}
        state[repo["name"]] = res["state"]
    added = update_held(held, flags)
    mode = "offline" if a.offline else "online"
    report = {"generated_at": utc_iso(), "mode": mode, "repos": results, "flags": [asdict(f) for f in flags],
              "held": sorted(held["held"]), "newly_held": sorted(set(added))}
    md = render_md(results, flags, held, mode)
    if not a.dry_run:
        write_json(state_file, state)
        write_json(held_path(cfg), held)
        if a.issue and cfg.get("runner_repo") and any(f.severity == HOLD for f in flags) and not a.offline:
            GitHub(cfg["bot_token_env"]).create_issue(
                cfg["runner_repo"], f"Audit flags {utc_iso()[:10]}: {len(added)} new held commit(s)", md,
                labels=["brain-audit"])
    if a.json:
        write_json(Path(a.json), report)
    if a.md:
        Path(a.md).parent.mkdir(parents=True, exist_ok=True)
        Path(a.md).write_text(md)
    if not a.json:
        print(json.dumps(report, indent=2))
    return 0


def cmd_held(a) -> int:
    held = load_held(load_config(a.config))
    for sha, e in sorted(held["held"].items()):
        print(f"{sha}  {e['repo']}  {', '.join(e['flags'])}  since {e['since']}")
    if not held["held"]:
        print("no held commits")
    return 0


def resolve_sha(held: dict, sha: str) -> str | None:
    hits = [s for s in held["held"] if s.startswith(sha)]
    return hits[0] if len(hits) == 1 else None


def cmd_clear(a) -> int:
    cfg = load_config(a.config)
    held = load_held(cfg)
    full = resolve_sha(held, a.sha)
    if not full:
        print(f"{a.sha} is not held (or the prefix is ambiguous)")
        return 1
    entry = held["held"].pop(full)
    held["cleared"][full] = {**entry, "cleared_by": a.by or os.environ.get("USER", "lead"), "cleared_at": utc_iso(),
                             "note": a.note or ""}
    write_json(held_path(cfg), held)
    print(f"cleared {full[:12]} ({', '.join(entry['flags'])}): the next sync may index it")
    return 0


def revert_plan(clone: Path, sha: str) -> tuple[dict[str, str | None], list[str], str]:
    info = commit_info(clone, sha)
    if not info["parents"]:
        raise SystemExit("cannot revert the first commit")
    parent = info["parents"][0]
    main = heads(clone)["main"]
    files: dict[str, str | None] = {}
    blocked = []
    for path in touched(clone, sha, info["parents"]):
        if show(clone, main, path) != show(clone, sha, path):
            blocked.append(path)
        files[path] = show(clone, parent, path)
    return files, blocked, main


def cmd_revert(a) -> int:
    cfg = load_config(a.config)
    repo = repo_by_name(cfg, a.repo)
    clone = repo["path"]
    sha = git(clone, "rev-parse", a.sha).strip()
    files, blocked, main = revert_plan(clone, sha)
    branch = f"bot/revert-{sha[:12]}"
    print(f"Revert plan for {repo['name']} {sha[:12]} on {branch} (base main {main[:12]}):")
    for p, t in sorted(files.items()):
        print(f"  {'delete ' if t is None else 'restore'} {p}")
    if blocked:
        print("Later commits changed: " + ", ".join(blocked) + ". Revert by hand; nothing was done.")
        return 1
    if not a.yes:
        print("NEEDS LEAD'S YES: re-run with --yes to make the branch and open the PR. It never pushes to main.")
        return 0
    msg = f"Revert {sha[:12]} (audit flag)\n\nPrepared by audit.py on the lead's yes."
    if a.offline or not repo.get("github"):
        new = commit_on_branch(clone, branch, main, files, msg, cfg["bot"])
        print(f"local branch {branch} at {new[:12]} (offline: not pushed, no PR)")
        return 0
    gh = GitHub(cfg["bot_token_env"])
    gh.commit_files(repo["github"], branch, files, msg, base_sha=main)
    held = load_held(cfg).get("held", {}).get(sha, {})
    pr = gh.create_pull(repo["github"], branch, "main", f"Revert {sha[:12]} (audit flag)",
                        f"The audit job flagged {sha} ({', '.join(held.get('flags', [])) or 'see BRAIN-HEALTH.md'}).\n\n"
                        "The lead said yes to this revert. A person reviews and merges it; the bot never pushes to main.")
    print(f"opened PR #{pr.get('number')} on {branch}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", required=True)
    r.add_argument("--offline", action="store_true")
    r.add_argument("--repo", action="append")
    r.add_argument("--json")
    r.add_argument("--md")
    r.add_argument("--issue", action="store_true", help="open an issue in runner_repo when commits are held")
    r.add_argument("--dry-run", action="store_true", help="do not move watermarks or write held.json")
    h = sub.add_parser("held")
    h.add_argument("--config", required=True)
    c = sub.add_parser("clear")
    c.add_argument("--config", required=True)
    c.add_argument("sha")
    c.add_argument("--by")
    c.add_argument("--note")
    v = sub.add_parser("revert")
    v.add_argument("--config", required=True)
    v.add_argument("--repo", required=True)
    v.add_argument("sha")
    v.add_argument("--yes", action="store_true")
    v.add_argument("--offline", action="store_true")
    a = ap.parse_args(argv)
    return {"run": cmd_run, "held": cmd_held, "clear": cmd_clear, "revert": cmd_revert}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
