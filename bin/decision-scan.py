#!/usr/bin/env python3
"""decision-scan.py: the nightly "Decisions to confirm" job in brain-runner, 02:00 IST (plan 7.3 to 7.8, 15.1).

  decision-scan.py run   --config repos.yaml [--offline] [--dry-run] [--no-apply] [--json OUT] [--now ISO]
  decision-scan.py apply --config repos.yaml [--offline] [--json OUT] [--now ISO]

run = apply (ticked cards in open confirm PRs), then scan:
  1. scan inbox/ and .brain-inbox/ on every branch (main, inbox, bot/*, claude/*, Codex branches...) of every
     brain and code repo in repos.yaml (online: ghapi; offline: the local clones, all branches fetched)
  2. validate each card (cards.validate); an invalid card becomes an issue for its author, never dropped silently
  3. dedupe by dedupe_key and text similarity ("possible duplicate": tick only one)
  4. conflict check, no LLM: supersedes / affects IDs and key terms against accepted decisions and wiki/rules/.
     A card that contradicts an accepted brand decision without naming it in supersedes is held: CONFLICT
  5. route: scope company -> org-brain, access leads -> restricted-brain, else the project brain; one rolling PR
     per decider on bot/confirm-<decider>, BRAND-WIDE cards alone at the top; no cards -> no PR (an empty one closes)
  6. SLA: a card pending over 7 days moves to decisions/open.md as OD-n, assigned to its decider
  7. emit JSON for brain-sync: pending cards for <project>-sessions (header `[PROPOSED card <ULID> · not a decision
     · tier T2 · proposed_by <role> · <date>]`, restricted cards never), standups, and items to forget.
apply: for each ticked card it assigns the next D-<P>-NNN (main + every open confirm PR, one repo at a time),
writes decisions/D-...md (status accepted, confirmed_by the decider, aliases [ULID]), log/YYYY-MM.md lines
(rejected: ULID + title only), regenerates indexes with check.py, all committed to the PR branch. Never to main.

Standup files (indexed into -sessions, never need main): `standups/<YYYY-MM-DD>_<person>.md` or
`inbox/standup-<YYYY-MM-DD>_<person>.md` with frontmatter `kind: standup, person, role, project, date` and the
sections `## Done`, `## Next`, `## Blocked`.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import difflib
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN.parent / "lib"))
sys.path.insert(0, str(BIN))

import cards as cardlib  # noqa: E402
from audit import People, at, commit_on_branch, heads, load_config, materialize, read_json, show, write_json  # noqa: E402
from brainlib import IST, join_frontmatter, next_decision_id, scan_text, split_frontmatter, utc_iso  # noqa: E402
from ghapi import GitHub, GitHubError  # noqa: E402
from yamlmini import load as yaml_load  # noqa: E402

SOURCES = ("inbox", ".brain-inbox")
CONFIRM = "bot/confirm-"
SLA_DAYS = 7
BRAND = re.compile(cardlib.SPEC["brand_terms"])
TICK = re.compile(r"^\s*[-*] \[([ xX])\] (accept|reject) `([0-9A-Za-z]{6,32})`", re.M)
STOP = {"that", "this", "with", "from", "into", "when", "then", "than", "will", "should", "must", "have", "been",
        "their", "there", "which", "what", "only", "also", "every", "each", "more", "most", "less", "first",
        "after", "before", "over", "under", "about", "make", "made", "uses", "using", "used", "goes", "stay"}
GENERATED = ("index.md", "decisions/index.md", "wiki/rules/index.md")


def terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9]{3,}", (text or "").lower()) if w not in STOP}


def one_line(text: str, n: int = 240) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip().replace("|", "/")
    return s[: n - 1] + "…" if len(s) > n else s


# ================================================================ readers ===
class GitReader:
    """Reads a local clone. Refs are shas, so a remote-tracking branch and a local one never mix up.
    Paths in and out are brain-relative; subdir is the brain's folder in the repo ('' = the root)."""

    def __init__(self, clone: Path, subdir: str = ""):
        self.clone, self.subdir = Path(clone), subdir
        self._refs: dict[str, str] | None = None

    def refs(self) -> dict[str, str]:
        if self._refs is None:
            self._refs = heads(self.clone)
        return self._refs

    def ls(self, ref: str, folder: str) -> list[str]:
        r = subprocess.run(["git", "-C", str(self.clone), "ls-tree", "--name-only", f"{ref}:{at(self.subdir, folder)}"],
                           capture_output=True, text=True)
        return [f"{folder}/{n}" for n in r.stdout.splitlines() if n.endswith(".md")] if r.returncode == 0 else []

    def read(self, ref: str, path: str) -> str | None:
        return show(self.clone, ref, at(self.subdir, path))


class GhReader:
    def __init__(self, gh: GitHub, repo: str, subdir: str = ""):
        self.gh, self.repo, self.subdir = gh, repo, subdir
        self._refs: dict[str, str] | None = None

    def refs(self) -> dict[str, str]:
        if self._refs is None:
            self._refs = {b["name"]: b["commit"]["sha"] for b in self.gh.list_branches(self.repo)}
        return self._refs

    def ls(self, ref: str, folder: str) -> list[str]:
        return [f"{folder}/{e['name']}" for e in self.gh.list_dir(self.repo, at(self.subdir, folder), ref)
                if e.get("type") == "file" and e["name"].endswith(".md")]

    def read(self, ref: str, path: str) -> str | None:
        return self.gh.get_file(self.repo, at(self.subdir, path), ref)


class View:
    """What a brain holds at one ref: manifest, lanes, decisions, open questions, log, rules."""

    def __init__(self, reader, ref: str):
        man = yaml_load(reader.read(ref, "schema/brain.manifest.yaml") or "") or {}
        self.project = man.get("project")
        self.prefix = "ORG" if self.project == "global" else man.get("prefix", "")
        self.sessions = (man.get("datasets") or {}).get("sessions") or f"{self.project}-sessions"
        self.lanes = yaml_load(reader.read(ref, "schema/lanes.yaml") or "") or {}
        self.lanes.setdefault("lanes", {})
        self.lanes["external"] = self.lanes.get("external") or []
        self.decisions: dict[str, dict] = {}
        for p in reader.ls(ref, "decisions"):
            if Path(p).name.startswith("D-"):
                meta, body = split_frontmatter(reader.read(ref, p) or "")
                if meta:
                    self.decisions[str(meta.get("id") or Path(p).stem)] = {"meta": meta, "body": body}
        self.open_text = reader.read(ref, "decisions/open.md") or ""
        self.log_text = "\n".join(reader.read(ref, p) or "" for p in reader.ls(ref, "log"))
        self.rules: dict[str, str] = {}
        for p in reader.ls(ref, "wiki/rules"):
            if p.endswith("/index.md"):
                continue
            for line in (reader.read(ref, p) or "").splitlines():
                m = re.match(r"^###\s+([A-Z]{1,6}-\d+)\s+·\s+(.+)$", line) or re.match(r"^\|\s*([A-Z]{1,6}-\d+)\s*\|\s*([^|]+)\|", line)
                if m:
                    self.rules[m.group(1)] = m.group(2).strip()

    def status_of(self, ulid: str) -> str | None:
        for did, d in self.decisions.items():
            if ulid in [str(a) for a in d["meta"].get("aliases") or []]:
                return did
        if ulid in self.open_text:
            return "open"
        if ulid in self.log_text:
            return "logged"
        return None


# ================================================================ writers ===
def in_repo(repo: dict, files: dict) -> dict:
    """Brain-relative paths -> repo paths (the brain may live in a sub-folder, repos.yaml `subdir`)."""
    return {at(repo.get("subdir", ""), rel): text for rel, text in files.items()}


class GitWriter:
    """Offline: commits go to local bot branches; a 'PR' is a JSON file in out/prs/<repo>/ (tick boxes there)."""

    def __init__(self, repo: dict, out_dir: Path, bot: dict):
        self.repo, self.clone, self.bot = repo, Path(repo["path"]), bot
        self.dir = out_dir / "prs" / repo["name"]

    def _file(self, branch: str) -> Path:
        return self.dir / (branch.replace("/", "__") + ".json")

    def find_pr(self, branch: str) -> dict | None:
        pr = read_json(self._file(branch), None)
        return pr if pr and pr.get("state") == "open" else None

    def list_open(self) -> list[dict]:
        return [pr for p in sorted(self.dir.glob("*.json")) if (pr := read_json(p, None)) and
                pr.get("state") == "open" and pr.get("branch", "").startswith(CONFIRM)]

    def open_pr(self, branch: str, title: str, body: str, reviewers: list[str]) -> dict:
        nums = [read_json(p, {}).get("number", 0) for p in self.dir.glob("*.json")] + [0]
        pr = {"number": max(nums) + 1, "branch": branch, "title": title, "body": body, "state": "open",
              "reviewers": reviewers, "comments": [], "created_at": utc_iso()}
        write_json(self._file(branch), pr)
        return pr

    def update_pr(self, pr: dict, body: str) -> None:
        pr = {**read_json(self._file(pr["branch"]), pr), "body": body}
        write_json(self._file(pr["branch"]), pr)

    def close_pr(self, pr: dict, note: str) -> None:
        write_json(self._file(pr["branch"]), {**read_json(self._file(pr["branch"]), pr), "state": "closed", "note": note})

    def comments(self, pr: dict) -> list[tuple[str, str]]:
        return [(c.get("user", "").lower(), c.get("body", "")) for c in read_json(self._file(pr["branch"]), pr).get("comments", [])]

    def branch_sha(self, branch: str) -> str | None:
        r = subprocess.run(["git", "-C", str(self.clone), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                           capture_output=True, text=True)
        return r.stdout.strip() or None

    def reset_branch(self, branch: str, sha: str) -> None:
        if not branch.startswith("bot/"):
            raise ValueError("the bot resets only its own bot/* branches")
        subprocess.run(["git", "-C", str(self.clone), "update-ref", f"refs/heads/{branch}", sha], check=True)

    def commit(self, branch: str, base: str, files: dict, message: str) -> str:
        return commit_on_branch(self.clone, branch, base, in_repo(self.repo, files), message, self.bot)

    def issue(self, title: str, body: str, assignees: list[str]) -> dict:
        path = self.dir / "issues.json"
        issues = read_json(path, [])
        for i in issues:
            if i["title"] == title and i.get("state", "open") == "open":
                return i
        issue = {"title": title, "body": body, "assignees": assignees, "state": "open", "created_at": utc_iso()}
        write_json(path, issues + [issue])
        return issue


class GhWriter:
    """Online: writes only through the bot token, only to bot/* branches, PRs and issues."""

    def __init__(self, repo: dict, gh: GitHub):
        self.repo, self.gh, self.full = repo, gh, repo["github"]

    @staticmethod
    def _pr(p: dict) -> dict:
        return {"number": p["number"], "branch": p["head"]["ref"], "body": p.get("body") or "", "title": p.get("title")}

    def find_pr(self, branch: str) -> dict | None:
        owner = self.full.split("/")[0]
        pulls = self.gh.list_pulls(self.full, "open", head=f"{owner}:{branch}")
        return self._pr(pulls[0]) if pulls else None

    def list_open(self) -> list[dict]:
        return [self._pr(p) for p in self.gh.list_pulls(self.full) if p["head"]["ref"].startswith(CONFIRM)]

    def open_pr(self, branch: str, title: str, body: str, reviewers: list[str]) -> dict:
        pr = self._pr(self.gh.create_pull(self.full, branch, "main", title, body))
        if reviewers:
            with contextlib.suppress(GitHubError):  # e.g. a reviewer without access: the body still names them
                self.gh.request_reviewers(self.full, pr["number"], reviewers)
        return pr

    def update_pr(self, pr: dict, body: str) -> None:
        self.gh.update_pull(self.full, pr["number"], body=body)

    def close_pr(self, pr: dict, note: str) -> None:
        self.gh.comment(self.full, pr["number"], note)
        self.gh.close_pull(self.full, pr["number"])

    def comments(self, pr: dict) -> list[tuple[str, str]]:
        n = pr["number"]
        items = self.gh.pr_reviews(self.full, n) + self.gh.issue_comments(self.full, n)
        return [(((c.get("user") or {}).get("login") or "").lower(), c.get("body") or "") for c in items]

    def branch_sha(self, branch: str) -> str | None:
        return self.gh.get_ref(self.full, branch)

    def reset_branch(self, branch: str, sha: str) -> None:
        if self.gh.get_ref(self.full, branch):
            self.gh.update_ref(self.full, branch, sha, force=True)
        else:
            self.gh.create_ref(self.full, branch, sha)

    def commit(self, branch: str, base: str, files: dict, message: str) -> str:
        head = self.gh.get_ref(self.full, branch)
        if head and head != base:
            raise RuntimeError(f"{branch} moved on GitHub ({head[:7]}, expected {base[:7]}): fetch and re-run")
        return self.gh.commit_files(self.full, branch, in_repo(self.repo, files), message, base_sha=base)

    def issue(self, title: str, body: str, assignees: list[str]) -> dict:
        for i in self.gh.list_issues(self.full, "open", labels="brain-card-invalid"):
            if i.get("title") == title:
                return i
        return self.gh.create_issue(self.full, title, body, labels=["brain-card-invalid"], assignees=assignees or None)


# ================================================================== items ===
@dataclass
class Item:
    card: cardlib.Card
    text: str
    path: str
    source: dict
    refs: list[str]
    target: dict | None = None
    hits: list[str] = field(default_factory=list)
    held: str | None = None
    dup_of: str | None = None

    @property
    def ulid(self) -> str:
        return self.card.ulid

    @property
    def f(self) -> dict:
        return self.card.fields

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def brand(self) -> bool:
        return bool(self.f.get("brand_wide"))


def parse_ticks(body: str) -> dict[str, str]:
    seen: dict[str, set] = {}
    for mark, action, ulid in TICK.findall(body or ""):
        if mark.lower() == "x":
            seen.setdefault(ulid, set()).add(action)
    return {u: next(iter(a)) for u, a in seen.items() if len(a) == 1}   # both ticked: ignored until fixed


def card_age_days(card: cardlib.Card, now: dt.datetime) -> float:
    try:
        t = dt.datetime.strptime(str(card.fields.get("decided_at"))[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return 0.0
    return (now - t).total_seconds() / 86400


def is_brand_decision(d: dict) -> bool:
    return bool(d["meta"].get("brand_wide") or BRAND.search(f"{d['meta'].get('title', '')} {d['body'][:600]}"))


def conflicts(item: Item, view: View) -> None:
    """Lexical conflict check (plan 7.4 step 4, 7.8 rule 3). Fills item.hits and item.held."""
    f = item.f
    sup = {str(s) for s in f.get("supersedes") or []}
    aff = {str(a) for a in f.get("affects") or []}
    t_card = terms(f"{f.get('title', '')} {f.get('decision', '')}")
    t_title = terms(f.get("title", ""))
    brand_card = item.brand or bool(BRAND.search(f"{f.get('title', '')} {f.get('decision', '')}"))
    for did, d in sorted(view.decisions.items()):
        meta = d["meta"]
        if meta.get("status") != "accepted":
            continue
        if did in sup:
            item.hits.append(f"supersedes {did} ({one_line(meta.get('title'), 80)})")
            continue
        why = []
        shared = aff & ({str(a) for a in meta.get("affects") or []} | {did})
        if shared:
            why.append("shares affects " + ", ".join(sorted(shared)))
        common = t_title & terms(meta.get("title", ""))
        if meta.get("lane") == f.get("lane") and len(common) >= 2:
            why.append("similar terms: " + ", ".join(sorted(common)))
        brand_dec = is_brand_decision(d)
        if brand_card and brand_dec:
            bt = {m.group(0).lower() for m in BRAND.finditer(f"{f.get('title', '')} {f.get('decision', '')}")} & \
                 {m.group(0).lower() for m in BRAND.finditer(f"{meta.get('title', '')} {d['body'][:600]}")}
            if bt:
                why.append("both decide " + ", ".join(sorted(bt)))
        if why:
            item.hits.append(f"may reverse {did} ({'; '.join(why)})")
            if brand_dec and not item.held:
                item.held = f"CONFLICT, not superseding {did}"
    for s in sorted(sup):
        if s.startswith("D-") and s not in view.decisions:
            item.hits.append(f"supersedes {s}, which is not on main")
    for rid, title in sorted(view.rules.items()):
        if rid in aff or rid in f"{f.get('decision', '')} {f.get('why', '')}":
            item.hits.append(f"touches rule {rid} ({one_line(title, 80)})")
        elif len(t_card & terms(title)) >= 2:
            item.hits.append(f"may conflict with rule {rid} ({one_line(title, 80)})")


def similar(a: Item, b: Item) -> bool:
    if cardlib.dedupe_key(a.card) == cardlib.dedupe_key(b.card):
        return True
    ta = one_line(f"{a.f.get('title', '')} {a.f.get('decision', '')}", 600).lower()
    tb = one_line(f"{b.f.get('title', '')} {b.f.get('decision', '')}", 600).lower()
    return a.f.get("lane") == b.f.get("lane") and difflib.SequenceMatcher(None, ta, tb).ratio() >= 0.85


def decision_file(did: str, item_f: dict, ulid: str, decider: str, where: str, today: str) -> str:
    meta = {"id": did, "title": item_f["title"], "status": "accepted", "lane": item_f["lane"],
            "access": item_f["access"], "scope": item_f["scope"], "decider": item_f["decider"],
            "confirmed_by": f"{decider} (PR review, {where})", "decided_at": item_f["decided_at"],
            "valid_from": today, "valid_to": None, "supersedes": list(item_f.get("supersedes") or []),
            "superseded_by": None, "affects": list(item_f.get("affects") or []), "aliases": [ulid],
            "kind": item_f["kind"], "proposed_by": item_f["proposed_by"]}
    if item_f.get("brand_wide"):
        meta["brand_wide"] = True
    session = f", {item_f['session']}" if item_f.get("session") else ""
    body = (f"# {did}: {item_f['title']}\n\n## Decision\n{item_f.get('decision', '').strip()}\n\n"
            f"## Why\n{item_f.get('why', '').strip()}\n\n## Rejected\n{(item_f.get('rejected') or 'None recorded.').strip()}\n\n"
            f"## Links\n- Card `{ulid}` ({item_f.get('tool', 'other')}{session})\n")
    return join_frontmatter(meta, body)


def stub_file(did: str, item_f: dict, ulid: str, decider: str, where: str, today: str) -> str:
    meta = {"id": did, "title": "Restricted decision (see restricted brain)", "status": "accepted",
            "lane": item_f["lane"], "access": "leads", "scope": item_f["scope"], "decider": item_f["decider"],
            "confirmed_by": f"{decider} (PR review, {where})", "decided_at": item_f["decided_at"],
            "valid_from": today, "valid_to": None, "supersedes": [], "superseded_by": None, "affects": [],
            "aliases": [ulid], "stub": True}
    return join_frontmatter(meta, "Restricted: see restricted brain.\n")


# ================================================================ scanner ===
class Scanner:
    def __init__(self, cfg: dict, offline: bool, now: dt.datetime, dry_run: bool = False, standup_days: int = 14):
        self.cfg, self.offline, self.now, self.dry_run = cfg, offline, now, dry_run
        self.today = now.astimezone(IST).date().isoformat()
        self.month = now.astimezone(IST).strftime("%Y-%m")
        self.standup_days = standup_days
        self.people = People(cfg["matrix"])
        self.repos = {r["name"]: r for r in cfg["repos"]}
        self._readers: dict[str, object] = {}
        self._writers: dict[str, object] = {}
        self._views: dict[tuple, View] = {}
        self._gh: dict[str, GitHub] = {}
        self.out: dict = {"generated_at": utc_iso(now), "mode": "offline" if offline else "online", "prs": [],
                          "invalid": [], "issues": [], "applied": [], "open_moves": [], "waiting": [], "warnings": [],
                          "errors": [], "sessions": [], "forget": [], "pending": 0}

    # ------------------------------------------------------- plumbing ---
    def online(self, repo: dict) -> bool:
        return not self.offline and bool(repo.get("github"))

    def gh(self, env: str) -> GitHub:
        if env not in self._gh:
            self._gh[env] = GitHub(env)
        return self._gh[env]

    def reader(self, repo: dict):
        if repo["name"] not in self._readers:
            self._readers[repo["name"]] = (GhReader(self.gh(repo["token_env"]), repo["github"], repo.get("subdir", ""))
                                           if self.online(repo) else GitReader(repo["path"], repo.get("subdir", "")))
        return self._readers[repo["name"]]

    def writer(self, repo: dict):
        if repo["name"] not in self._writers:
            # each repo is written with its own account's App token: one installation cannot reach another account
            self._writers[repo["name"]] = (GhWriter(repo, self.gh(repo.get("bot_token_env") or self.cfg["bot_token_env"])) if self.online(repo)
                                           else GitWriter(repo, self.cfg["out_dir"], self.cfg["bot"]))
        return self._writers[repo["name"]]

    def view(self, repo: dict, ref: str | None = None) -> View:
        rd = self.reader(repo)
        ref = ref or rd.refs()["main"]
        key = (repo["name"], ref)
        if key not in self._views:
            self._views[key] = View(rd, ref)
        return self._views[key]

    def confirm_views(self, repo: dict) -> list[tuple[str, View]]:
        return [(b, self.view(repo, sha)) for b, sha in sorted(self.reader(repo).refs().items()) if b.startswith(CONFIRM)]

    def target_for(self, route: str, src: dict) -> dict | None:
        if route == "restricted":
            return next((r for r in self.repos.values() if r["restricted"]), None)
        if route == "org":
            return next((r for r in self.repos.values() if r["kind"] == "org"), None)
        if src["restricted"] or src["kind"] == "org":
            return src
        return self.repos.get(src.get("brain")) if src["kind"] == "code" else src

    def project_repo(self, project: str) -> dict | None:
        for r in self.repos.values():
            if r["kind"] == "brain" and not r["restricted"] and (r.get("project") or self.view(r).project) == project:
                return r
        return None

    @contextlib.contextmanager
    def lock(self, repo: dict):
        import fcntl
        p = self.cfg["state_dir"] / "locks" / f"{repo['name']}.lock"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)   # ID assignment: one at a time per repo (plus the Actions concurrency group)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    # -------------------------------------------------------- collect ---
    def collect(self) -> tuple[dict[str, Item], list[tuple]]:
        found: dict[str, Item] = {}
        standups: dict[tuple, tuple] = {}
        for repo in self.repos.values():
            rd = self.reader(repo)
            try:
                refs = rd.refs()
            except Exception as e:  # noqa: BLE001 (one unreadable repo must not stop the night)
                self.out["errors"].append(f"{repo['name']}: cannot list branches: {str(e)[:200]}")
                continue
            for ref_name, sha in sorted(refs.items(), key=lambda kv: (kv[0] != "main", kv[0])):
                for folder in (*SOURCES, "standups"):
                    for path in rd.ls(sha, folder):
                        name = Path(path).name
                        if name == "_TEMPLATE.md":
                            continue
                        if folder == "standups" or name.startswith("standup-"):
                            standups.setdefault((repo["name"], name), (repo, sha, path))
                            continue
                        where = f"{repo['name']}@{ref_name}"
                        if name in found:
                            found[name].refs.append(where)
                            continue
                        text = rd.read(sha, path) or ""
                        found[name] = Item(cardlib.parse_card(name, text), text, path, repo, [where])
        return found, list(standups.values())

    # -------------------------------------------------------- process ---
    def process(self, found: dict[str, Item]) -> list[Item]:
        pending: list[Item] = []
        for item in found.values():
            target = self.target_for(cardlib.route(item.card), item.source)
            if target is None:
                self.invalid(item, ["no target brain in repos.yaml for this card (scope company needs org-brain, "
                                    "access leads needs restricted-brain, a code repo needs `brain:`)"])
                continue
            item.target = target
            tv = self.view(target)
            done = tv.status_of(item.ulid)
            if done:
                if not target["restricted"] and not item.source["restricted"]:
                    self.out["forget"].append({"dataset": tv.sessions, "name": f"card-{item.ulid}", "why": done})
                continue
            if any(v.status_of(item.ulid) for _b, v in self.confirm_views(target)):
                continue   # applied or moved on an open confirm PR: waits for that merge
            cardlib.validate(item.card, tv.lanes, tv.project, target["restricted"], tv.lanes["external"])
            if item.card.errors:
                self.invalid(item, item.card.errors)
                continue
            if target["restricted"] and not item.source["restricted"]:
                self.out["warnings"].append(f"leads card {item.ulid} sits in {item.source['name']} ({item.path}): "
                                            "the bot routes it to restricted-brain; remove it from that repo")
            pending.append(item)
        return pending

    def invalid(self, item: Item, errors: list[str]) -> None:
        rec = {"ulid": item.ulid, "repo": item.source["name"], "path": item.path, "refs": item.refs,
               "proposed_by": item.card.fields.get("proposed_by") or item.card.meta.get("proposed_by"), "errors": errors}
        self.out["invalid"].append(rec)
        body = (f"The nightly decision scan could not use the card `{item.path}` (on {', '.join(item.refs)}).\n\n"
                f"Proposed by: {rec['proposed_by'] or 'unknown'}\n\nProblems:\n" + "\n".join(f"- {e}" for e in errors) +
                "\n\nFix: write a NEW card file from `inbox/_TEMPLATE.md` (cards are never edited) and delete this one. "
                "Nothing was dropped: this issue stays open until the card is fixed or removed.")
        if not self.dry_run:
            try:
                self.writer(item.source).issue(f"Decision card {item.ulid} is invalid", body, [])
                self.out["issues"].append({"repo": item.source["name"], "ulid": item.ulid})
            except Exception as e:  # noqa: BLE001
                self.out["errors"].append(f"issue for {item.ulid}: {str(e)[:200]}")

    # ---------------------------------------------------------- build ---
    def build(self, pending: list[Item]) -> None:
        groups: dict[tuple, list[Item]] = {}
        for it in pending:
            groups.setdefault((it.target["name"], it.f["decider"]), []).append(it)
        for repo in self.repos.values():   # deciders with an open PR but no cards tonight: close or keep
            if repo["kind"] == "code":
                continue
            try:
                for pr in self.writer(repo).list_open():
                    groups.setdefault((repo["name"], pr["branch"][len(CONFIRM):]), [])
            except Exception as e:  # noqa: BLE001
                self.out["errors"].append(f"{repo['name']}: cannot list PRs: {str(e)[:200]}")
        for (name, decider), items in sorted(groups.items()):
            try:
                self.build_one(self.repos[name], decider, items)
            except Exception as e:  # noqa: BLE001
                self.out["errors"].append(f"{name} {CONFIRM}{decider}: {str(e)[:300]}")

    def build_one(self, repo: dict, decider: str, items: list[Item]) -> None:
        branch = CONFIRM + decider
        tv = self.view(repo)
        moves = [i for i in items if card_age_days(i.card, self.now) > SLA_DAYS]
        live = sorted((i for i in items if i not in moves), key=lambda i: (str(i.f.get("decided_at")), i.ulid))
        for it in live:
            conflicts(it, tv)
        offered = [i for i in live if not i.held]
        for k, it in enumerate(offered):
            for prev in offered[:k]:
                if not prev.dup_of and similar(prev, it):
                    it.dup_of = prev.ulid
                    break
        held = [i for i in live if i.held]
        rd, w = self.reader(repo), self.writer(repo)
        pr = w.find_pr(branch)
        bsha = w.branch_sha(branch)
        applied = []
        if pr and bsha:
            bv = self.view(repo, bsha)
            applied = [(did, d["meta"]) for did, d in sorted(bv.decisions.items()) if did not in tv.decisions]
        if not live and not moves and not applied:
            if pr and not self.dry_run:
                w.close_pr(pr, "No cards are pending for this decider tonight: closed by the nightly scan.")
            self.out["prs"].append({"repo": repo["name"], "decider": decider, "action": "closed" if pr else "none"})
            return
        main_sha = rd.refs()["main"]
        fresh = not (pr and bsha)
        base = main_sha if fresh else bsha
        on_branch = {Path(p).name for p in rd.ls(base, "inbox")}
        files: dict[str, str | None] = {f"inbox/{i.name}": i.text for i in live if i.name not in on_branch}
        od_rows = []
        if moves:
            open_now = rd.read(base, "decisions/open.md") or ""
            used = re.findall(r"\bOD-(\d+)\b", open_now + tv.open_text + "".join(v.open_text for _b, v in self.confirm_views(repo)))
            n = max([int(x) for x in used] + [0])
            for it in sorted(moves, key=lambda i: str(i.f.get("decided_at"))):
                n += 1
                od_rows.append((f"OD-{n}", it))
                if it.name in on_branch:
                    files[f"inbox/{it.name}"] = None
            rows = "".join(f"| {od} | {one_line(it.f['title'], 120)} (card `{it.ulid}`, pending since "
                           f"{str(it.f['decided_at'])[:10]}) | {it.f['lane']} | {decider} | {self.today} |\n" for od, it in od_rows)
            files["decisions/open.md"] = open_now.rstrip("\n") + "\n" + rows
            for od, it in od_rows:
                self.out["open_moves"].append({"repo": repo["name"], "od": od, "ulid": it.ulid, "decider": decider})
        ticks = parse_ticks(pr["body"]) if pr else {}
        body = self.render(repo, decider, offered, held, od_rows, applied, ticks)
        action = "updated" if pr else "opened"
        if not self.dry_run:
            if fresh and bsha and bsha != main_sha:
                w.reset_branch(branch, main_sha)   # no open PR: start the bot's branch again from main
            if files or fresh:
                w.commit(branch, base, files, f"Decisions to confirm ({decider}): {len(live)} pending card(s)"
                         + (f", {len(od_rows)} moved to open.md" if od_rows else ""))
            if pr:
                w.update_pr(pr, body)
            else:
                pr = w.open_pr(branch, f"Decisions to confirm: {decider}", body, sorted(self.people.logins(decider)))
        self.out["prs"].append({"repo": repo["name"], "decider": decider, "action": action, "branch": branch,
                                "number": pr and pr.get("number"), "cards": [i.ulid for i in offered],
                                "held": [i.ulid for i in held], "brand_wide": [i.ulid for i in offered if i.brand]})

    def render(self, repo: dict, decider: str, offered, held, od_rows, applied, ticks) -> str:
        logins = sorted(self.people.logins(decider))
        L = [f"<!-- brain-bot:confirm repo={repo['name']} decider={decider} -->",
             f"# Decisions to confirm: {decider} ({repo['name']})", "",
             "Rebuilt by the nightly scan (02:00 IST). Under each card tick **accept** or **reject**; the bot then adds "
             "the decision file, its ID and the log line to this branch. Unticked cards stay pending; after 7 days "
             "they move to `decisions/open.md`. When done, approve and merge by hand (the bot never merges).", ""]

        def block(i: Item, label: str = "") -> list[str]:
            x = lambda a: "x" if ticks.get(i.ulid) == a else " "  # noqa: E731
            out = [f"- {label}`{i.ulid}` **{one_line(i.f['title'], 140)}** · kind: {i.f['kind']} · lane: {i.f['lane']} "
                   f"· proposed_by: {i.f['proposed_by']} · {str(i.f['decided_at'])[:10]} · from {i.refs[0]}",
                   f"  - [{x('accept')}] accept `{i.ulid}`", f"  - [{x('reject')}] reject `{i.ulid}`",
                   f"  - Decision: {one_line(i.f.get('decision'), 300)}"]
            out += [f"  - {h}" for h in i.hits]
            if i.dup_of:
                out.append(f"  - possible duplicate of `{i.dup_of}`: accept only one (merge into one)")
            return out
        brand = [i for i in offered if i.brand]
        if brand:
            L += ["## BRAND-WIDE (approve each one alone)", "",
                  "> Each BRAND-WIDE card needs its own review comment, exactly `approve BRAND-WIDE <ULID>`. "
                  "A tick alone is not enough: the bot waits for the comment, and the audit job flags a BRAND-WIDE "
                  "card merged without it.", ""]
            for i in brand:
                L += block(i, "**BRAND-WIDE** ")
            L.append("")
        normal = [i for i in offered if not i.brand]
        if normal:
            L += ["## Cards", ""]
            for i in normal:
                L += block(i)
            L.append("")
        if held:
            L += ["## Held: CONFLICT, not superseding", "",
                  "Not offered for accepting. The author writes a new card that names the decision it replaces in "
                  "`supersedes:`, or the decider rejects it here.", ""]
            for i in held:
                L += [f"- `{i.ulid}` **{one_line(i.f['title'], 140)}** · {i.held} · proposed_by: {i.f['proposed_by']}",
                      f"  - [{'x' if ticks.get(i.ulid) == 'reject' else ' '}] reject `{i.ulid}`"]
                L += [f"  - {h}" for h in i.hits]
            L.append("")
        if applied:
            L += ["## Applied on this branch (merge to confirm)", ""]
            L += [f"- {did}: {one_line(m.get('title'), 140)} (card `{', '.join(map(str, m.get('aliases') or []))}`)" for did, m in applied]
            L.append("")
        if od_rows:
            L += ["## Moved to open questions tonight (pending over 7 days)", ""]
            L += [f"- {od}: {one_line(it.f['title'], 140)} (card `{it.ulid}`)" for od, it in od_rows]
            L.append("")
        L.append("Decider: " + (" ".join(f"@{x}" for x in logins) if logins else
                                f"no GitHub login for {decider} in access-matrix.yaml"))
        return "\n".join(L) + "\n"

    # ---------------------------------------------------------- apply ---
    def apply(self) -> None:
        for repo in self.repos.values():
            if repo["kind"] == "code":
                continue
            try:
                prs = self.writer(repo).list_open()
            except Exception as e:  # noqa: BLE001
                self.out["errors"].append(f"{repo['name']}: cannot list PRs: {str(e)[:200]}")
                continue
            for pr in prs:
                ticks = parse_ticks(pr["body"])
                if not ticks:
                    continue
                try:
                    with self.lock(repo):
                        self.apply_pr(repo, pr, ticks)
                except Exception as e:  # noqa: BLE001
                    self.out["errors"].append(f"apply {repo['name']} #{pr.get('number')}: {str(e)[:300]}")

    def taken_ids(self, repo: dict) -> set[str]:
        """Decision IDs on main plus every open confirm branch (read from the local clone, fetched first)."""
        rd = GitReader(repo["path"], repo.get("subdir", ""))
        out: set[str] = set()
        for b, sha in rd.refs().items():
            if b == "main" or b.startswith(CONFIRM):
                out |= {Path(p).stem for p in rd.ls(sha, "decisions") if Path(p).name.startswith("D-")}
        return out

    def edit_branch(self, repo: dict, branch: str, fn, message: str) -> list[str]:
        """Materialize the branch (or main) from the local clone, let fn edit it, regenerate indexes with check.py,
        and commit only the changed files to the branch. Returns the changed paths."""
        clone = Path(repo["path"])
        hs = heads(clone)
        base = hs.get(branch) or hs["main"]
        with tempfile.TemporaryDirectory() as td:
            sub = repo.get("subdir", "")
            tree = materialize(clone, base, Path(td) / "tree", sub)
            changed = set(fn(tree))
            if not changed:
                return []
            r = subprocess.run([sys.executable, str(BIN / "check.py"), "--root", str(tree), "--quiet"],
                               capture_output=True, text=True)
            if r.returncode != 0:
                errs = [ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith("error")]
                raise RuntimeError("check.py failed on the result, nothing committed: " + "; ".join(errs[:4]))
            for rel in GENERATED:
                if (tree / rel).exists() and (tree / rel).read_text(encoding="utf-8") != (show(clone, base, at(sub, rel)) or ""):
                    changed.add(rel)
            files = {rel: ((tree / rel).read_text(encoding="utf-8") if (tree / rel).exists() else None) for rel in sorted(changed)}
            if self.dry_run:
                return sorted(files)
            w = self.writer(repo)
            if not hs.get(branch) and w.branch_sha(branch):
                raise RuntimeError(f"{branch} exists on GitHub but not in the clone: fetch all branches first")
            w.commit(branch, base, files, message)
            return sorted(files)

    def apply_pr(self, repo: dict, pr: dict, ticks: dict[str, str]) -> None:
        branch, decider = pr["branch"], pr["branch"][len(CONFIRM):]
        where = f"{repo['name']}#{pr['number']}"
        decider_logins = self.people.logins(decider)
        comments = self.writer(repo).comments(pr)
        taken = self.taken_ids(repo)
        proj_repo = None
        stubs: list[tuple[str, dict, str]] = []
        done: list[dict] = []

        def brand_ok(ulid: str) -> bool:
            return any(re.search(rf"(?im)^\s*approve BRAND-WIDE {re.escape(ulid)}\s*$", body) and not self.people.is_bot(lg)
                       and (lg in decider_logins or not decider_logins) for lg, body in comments)

        def edit(tree: Path) -> list[str]:
            nonlocal proj_repo, taken
            changed: list[str] = []
            bv = View(_TreeReader(tree), "-")
            log_lines = []
            for ulid, action in sorted(ticks.items()):
                if bv.status_of(ulid):
                    continue
                hits = sorted((tree / "inbox").glob(f"*_{ulid}.md"))
                if not hits:
                    self.out["warnings"].append(f"{where}: ticked card {ulid} is not on {branch}")
                    continue
                card = cardlib.parse_card(hits[0].name, hits[0].read_text(encoding="utf-8"))
                cardlib.validate(card, bv.lanes, bv.project, repo["restricted"], bv.lanes["external"])
                if card.errors:
                    self.out["warnings"].append(f"{where}: card {ulid} no longer valid: {card.errors[0]}")
                    continue
                f = card.fields
                if action == "accept":
                    probe = Item(card, "", hits[0].name, repo, [])
                    conflicts(probe, self.view(repo))
                    if probe.held:
                        self.out["warnings"].append(f"{where}: {ulid} is held ({probe.held}): not accepted")
                        continue
                    if f.get("brand_wide") and not brand_ok(ulid):
                        self.out["waiting"].append({"repo": repo["name"], "ulid": ulid,
                                                    "why": f"needs the review comment `approve BRAND-WIDE {ulid}`"})
                        continue
                    prefix = bv.prefix
                    if repo["restricted"]:
                        proj_repo = self.project_repo(str(f.get("project")))
                        if proj_repo is None:
                            raise RuntimeError(f"no project brain for {f.get('project')} in repos.yaml")
                        prefix = self.view(proj_repo).prefix
                        taken |= self.taken_ids(proj_repo)
                    did = next_decision_id(tree, prefix, taken)
                    taken.add(did)
                    (tree / "decisions" / f"{did}.md").write_text(
                        decision_file(did, f, ulid, decider, where, self.today), encoding="utf-8")
                    changed.append(f"decisions/{did}.md")
                    for sid in f.get("supersedes") or []:
                        sp = tree / "decisions" / f"{sid}.md"
                        if sp.exists():
                            meta, body = split_frontmatter(sp.read_text(encoding="utf-8"))
                            meta.update({"status": "superseded", "superseded_by": did, "valid_to": self.today})
                            sp.write_text(join_frontmatter(meta, body), encoding="utf-8")
                            changed.append(f"decisions/{sid}.md")
                    log_lines.append(f"- {self.today}: {did} accepted: {one_line(f['title'], 140)} "
                                     f"(card {ulid}, confirmed by {decider} in {where})")
                    if repo["restricted"]:
                        stubs.append((did, f, ulid))
                    done.append({"repo": repo["name"], "ulid": ulid, "id": did, "action": "accepted"})
                else:
                    log_lines.append(f"- {self.today}: card {ulid} rejected: {one_line(f['title'], 140)}")
                    done.append({"repo": repo["name"], "ulid": ulid, "action": "rejected"})
                hits[0].unlink()
                changed.append(f"inbox/{hits[0].name}")
            if log_lines:
                lp = tree / "log" / f"{self.month}.md"
                text = lp.read_text(encoding="utf-8") if lp.exists() else (
                    f"# Log {self.month}\n\nAppend-only. One line per change to the brain's knowledge: date, what changed, source.\n\n")
                lp.parent.mkdir(exist_ok=True)
                lp.write_text(text.rstrip("\n") + "\n" + "\n".join(log_lines) + "\n", encoding="utf-8")
                changed.append(f"log/{self.month}.md")
            return changed

        self.edit_branch(repo, branch, edit, f"Apply ticked cards from {where}")
        self.out["applied"] += done
        if stubs and proj_repo:
            def add_stubs(tree: Path) -> list[str]:
                out = []
                for did, f, ulid in stubs:
                    (tree / "decisions" / f"{did}.md").write_text(stub_file(did, f, ulid, decider, where, self.today), encoding="utf-8")
                    out.append(f"decisions/{did}.md")
                return out
            with self.lock(proj_repo):
                self.edit_branch(proj_repo, branch, add_stubs, f"Stubs for restricted decisions from {where}")

    # -------------------------------------------------------- outputs ---
    def sessions(self, pending: list[Item], standups: list[tuple]) -> None:
        moved = {m["ulid"] for m in self.out["open_moves"]}
        for it in pending:
            if it.target["restricted"] or it.source["restricted"]:
                continue   # restricted cards never reach -sessions
            if it.ulid in moved:   # SLA: now an OD-n, forgotten from -sessions (plan 7.5)
                self.out["forget"].append({"dataset": self.view(it.target).sessions, "name": f"card-{it.ulid}", "why": "open"})
                continue
            f = it.f
            role = str(f.get("proposed_by", "")).split("@")[0]
            head = (f"[PROPOSED card {it.ulid} · not a decision · tier T2 · proposed_by {role} · "
                    f"{str(f.get('decided_at'))[:10]}]")
            text = (f"{head}\n{f['title']}\n\nDecision (proposed): {f.get('decision', '').strip()}\n\n"
                    f"Why: {f.get('why', '').strip()}\n\nLane: {f['lane']} · decider: {f['decider']} · kind: {f['kind']}"
                    f" · project: {f.get('project')}" + (f"\n{it.held}" if it.held else ""))
            self.out["sessions"].append({"kind": "card", "dataset": self.view(it.target).sessions,
                                         "name": f"card-{it.ulid}", "text": text, "repo": it.target["name"],
                                         "tags": ["status:proposed", "tier:T2", "doc:card", f"project:{f.get('project')}",
                                                  f"lane:{f['lane']}"]})
        seen = set()
        for repo, sha, path in standups:
            if repo["restricted"]:
                continue
            text = self.reader(repo).read(sha, path) or ""
            meta, body = split_frontmatter(text)
            problems = []
            if not meta or meta.get("kind") != "standup":
                problems.append("frontmatter must have kind: standup")
            meta = meta or {}
            date = str(meta.get("date", ""))
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                problems.append("date must be YYYY-MM-DD")
            if not meta.get("person"):
                problems.append("person is missing")
            hits = scan_text(text)
            problems += [f"{h.kind} pattern '{h.name}' found ({h.excerpt})" for h in hits]
            if problems:
                self.out["invalid"].append({"standup": path, "repo": repo["name"], "errors": problems})
                continue
            age = (self.now.astimezone(IST).date() - dt.date.fromisoformat(date)).days
            if age > self.standup_days:
                continue
            brain = self.repos.get(repo.get("brain")) if repo["kind"] == "code" else repo
            if brain is None:
                continue
            bview = self.view(brain)
            project = meta.get("project") or bview.project
            name = f"standup-{project}-{date}-{re.sub(r'[^a-z0-9-]+', '-', str(meta['person']).lower()).strip('-')}"
            if name in seen:
                continue
            seen.add(name)
            head = (f"[STANDUP {meta['person']} · {meta.get('role', 'unknown')} · {date} · project:{project} · "
                    "tier T2 · not a decision]")
            self.out["sessions"].append({"kind": "standup", "dataset": bview.sessions, "name": name,
                                         "text": f"{head}\n{body.strip()}", "repo": brain["name"],
                                         "tags": ["doc:standup", "tier:T2", f"project:{project}", f"date:{date}"]})

    # ------------------------------------------------------------ run ---
    def run(self, do_apply: bool = True, do_scan: bool = True) -> dict:
        if do_apply:
            self.apply()
            self._readers.clear()
            self._views.clear()   # re-read after the apply commits
        if do_scan:
            found, standups = self.collect()
            pending = self.process(found)
            self.out["pending"] = len(pending)
            self.build(pending)
            self.sessions(pending, standups)
        return self.out


class _TreeReader:
    """Reads a materialized tree with the same interface as GitReader (ref ignored)."""

    def __init__(self, root: Path):
        self.root = root

    def ls(self, _ref: str, folder: str) -> list[str]:
        d = self.root / folder
        return [f"{folder}/{p.name}" for p in sorted(d.glob("*.md"))] if d.exists() else []

    def read(self, _ref: str, path: str) -> str | None:
        p = self.root / path
        return p.read_text(encoding="utf-8") if p.exists() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--config", required=True)
        p.add_argument("--offline", action="store_true")
        p.add_argument("--dry-run", action="store_true", help="compute everything, write nothing (no commits, PRs, issues)")
        p.add_argument("--json", help="write the result (PRs, invalid cards, sessions items) here")
        p.add_argument("--now", help="ISO time, for tests and replays (default: now)")
        p.add_argument("--standup-days", type=int, default=14)
        if name == "run":
            p.add_argument("--no-apply", action="store_true")
    a = ap.parse_args(argv)
    now = (dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else dt.datetime.now(dt.timezone.utc))
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    s = Scanner(load_config(a.config), a.offline, now, a.dry_run, a.standup_days)
    out = s.run(do_apply=not getattr(a, "no_apply", False), do_scan=a.cmd == "run")
    if a.json:
        write_json(Path(a.json), out)
    else:
        print(json.dumps(out, indent=2))
    for e in out["errors"]:  # always visible in the job log, not only in the JSON file
        print(f"::error::decision-scan: {e}", file=sys.stderr)
    return 1 if out["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
