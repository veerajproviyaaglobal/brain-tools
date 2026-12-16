#!/usr/bin/env python3
"""brain-doctor: read-only check of one Mac's brain setup (plan 8.2). Run at kickoff, after any setup change, weekly.

  brain-doctor.py [--machine FILE] [--datasets FILE] [--offline] [--extra-path DIR ...]

Prints one ✔ / ✘ / – table for the machine and one per project. ✘ = must fix; – = cannot be checked here (not
configured, offline, placeholder). Exit 1 on any ✘. Writes nothing; never prints a key or an .env value.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import Report  # noqa: E402
from setuplib import (  # noqa: E402
    CODEX_RULES_NAME, FALSE, GLOBAL_START, READ_IDS, claude_permissions, claude_plugin_version, codex_plugin_version,
    codex_rules_text, global_values, has_hooks, home, is_git, git_out, load_datasets, load_json_file, load_machine,
    load_setup, load_state, missing_permissions, parse_env_file, parse_envrc, read_ids, render_hooks, state_problems,
)

OK, BAD, NA = "✔", "✘", "–"
ADMIN_CAP = re.compile(r"(?i)manage|admin|delete|grant|role|permission|owner")
SCAN_FILES = ("AGENTS.md", "CLAUDE.md")
SCAN_DIRS = (".claude", ".codex", ".github/workflows", "scripts")
SKIP_DIRS = {".git", ".trash", "node_modules", "worktrees", "projects", "__pycache__", "backups"}
MAX_SCAN_BYTES = 1_000_000
# An old path is "distinctive" when it can only mean the old brain: a numbered file (00-START.md), a sub-path
# (tools/sync.sh) or a CAPS-HYPHEN name (OPEN-DECISIONS.md). Generic names (bible/, sources/, CHANGELOG.md) count
# only when written after "brain/", so other tools' own sources/ or CHANGELOG.md are not flagged.
DISTINCTIVE = re.compile(r"^\d\d-|.+/.+|^[A-Z]+-[A-Z-]+\.md$")


def _load_check():
    spec = importlib.util.spec_from_file_location("brain_check", Path(__file__).resolve().parent / "check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tilde(p) -> str:
    s, h = str(p), str(home())
    return "~" + s[len(h):] if s == h or s.startswith(h + os.sep) else s


class Table:
    def __init__(self, title: str):
        self.title, self.rows = title, []

    def add(self, ok, check: str, where, detail: str = "") -> None:
        mark = NA if ok is None else (OK if ok else BAD)
        self.rows.append((mark, check, tilde(where) if where else "", detail))

    @property
    def failed(self) -> bool:
        return any(r[0] == BAD for r in self.rows)

    def print(self) -> None:
        print(f"\n{self.title}")
        if not self.rows:
            print("  (nothing to check)")
            return
        w1 = max(len(r[1]) for r in self.rows)
        w2 = max(len(r[2]) for r in self.rows)
        for mark, check, where, detail in self.rows:
            print(f"  {mark}  {check.ljust(w1)}  {where.ljust(w2)}  {detail}".rstrip())


def env_sources(folder: Path) -> list[tuple[Path, dict]]:
    out = []
    for name in ("settings.json", "settings.local.json"):
        p = folder / ".claude" / name
        try:
            out.append((p, dict(load_json_file(p).get("env") or {})))
        except ValueError:
            out.append((p, {"__invalid__": "1"}))
    out.append((folder / ".envrc", parse_envrc(folder / ".envrc")))
    return out


def settings(folder: Path) -> dict:
    try:
        return load_json_file(folder / ".claude" / "settings.local.json")
    except ValueError:
        return {}


def same_tree(a: Path, b: Path) -> bool:
    """Same file content (files) or same relative files and contents (folders)."""
    if a.is_file() and b.is_file():
        return a.read_bytes() == b.read_bytes()
    if a.is_dir() and b.is_dir():
        fa = {p.relative_to(a): p for p in a.rglob("*") if p.is_file()}
        fb = {p.relative_to(b): p for p in b.rglob("*") if p.is_file()}
        return fa.keys() == fb.keys() and all(fa[k].read_bytes() == fb[k].read_bytes() for k in fa)
    return False


def copy_row(t: Table, check: str, path: Path, src: Path) -> None:
    """A file or folder that should be a link to src: ✔ link, ✘ copy (same or drifted), – missing."""
    if path.is_symlink():
        ok = os.path.realpath(path) == os.path.realpath(src)
        t.add(ok, check, path, "link to the source" if ok else f"link points elsewhere ({tilde(os.readlink(path))})")
    elif path.exists():
        t.add(False, check, path, "a COPY, not a link: " + ("same content today, will drift" if same_tree(path, src) else "drifted from the source"))
    else:
        t.add(None, check, path, "not there")


# ----------------------------------------------------------------- machine ---
def machine_table(ctx) -> Table:
    t = Table(f"machine ({tilde(ctx.machine.path)})")
    envp = home() / ".cognee" / ".env"
    want = global_values()
    if not envp.is_file():
        t.add(False, "global env (13.1)", envp, "missing: run brain-setup --apply --only key")
        t.add(False, "capture off (global)", envp, "no file: the plugin default is capture ON")
    else:
        have = parse_env_file(envp)
        text = envp.read_text()
        diff = [k for k, v in want.items() if have.get(k) != v]
        mode = envp.stat().st_mode & 0o777
        t.add(not diff and mode == 0o600 and GLOBAL_START in text, "global env (13.1)", envp,
              ("differs: " + ", ".join(diff[:6]) + ("…" if len(diff) > 6 else "") + "; " if diff else "") +
              (f"mode {mode:o} (want 600)" if mode != 0o600 else "mode 600") +
              ("" if GLOBAL_START in text else "; no brain-setup block"))
        cap = have.get("COGNEE_CAPTURE")
        t.add(cap is not None and cap.strip().lower() in FALSE, "capture off (global)", envp,
              "COGNEE_CAPTURE=false" if cap is not None and cap.strip().lower() in FALSE
              else ("not set: the plugin default is capture ON" if cap is None else "COGNEE_CAPTURE is ON"))
        redact_row(t, envp, have, want)
        key_check(t, ctx, envp, have)
    shell = os.environ.get("COGNEE_CAPTURE")
    if shell is not None:
        t.add(shell.strip().lower() in FALSE, "capture off (shell env)", None, "COGNEE_CAPTURE is exported in this shell")
    setup = ctx.setup
    for tool, have_v in (("claude", claude_plugin_version(setup)), ("codex", codex_plugin_version(setup))):
        pin = setup["plugins"][tool]["pinned"]
        name = f"plugin version ({tool})"
        if not have_v:
            t.add(None, name, None, f"not installed or not found (pinned {pin or 'not set'})")
        elif not pin:
            t.add(None, name, None, f"installed {have_v}; no pin set in schema/setup.yaml")
        else:
            t.add(have_v == pin, name, None, f"installed {have_v}, pinned {pin}")
    cx = home() / ".codex"
    if cx.is_dir():
        try:
            miss = has_hooks(load_json_file(cx / "hooks.json").get("hooks"), render_hooks("codex"))
        except ValueError:
            miss = ["hooks.json is not valid JSON"]
        t.add(not miss, "hooks (Codex)", cx / "hooks.json", "missing: " + "; ".join(miss) if miss else "all brain hooks present")
        rules = cx / "rules" / CODEX_RULES_NAME
        ok = rules.is_file() and rules.read_text() == codex_rules_text()
        t.add(ok, "guards (Codex rules)", rules, "match schema/never-do.yaml" if ok else ("missing" if not rules.is_file() else "out of date"))
    else:
        t.add(None, "hooks / guards (Codex)", cx, "Codex not set up on this Mac")
    if ctx.machine.own_mac:
        src = home() / ".claude" / "CLAUDE.md"
        if (cx / "AGENTS.md").exists() or (cx / "AGENTS.md").is_symlink():
            copy_row(t, "Codex global rules", cx / "AGENTS.md", src)
        cs, xs = home() / ".claude" / "skills", home() / ".agents" / "skills"
        copies = [d for d in sorted(xs.iterdir()) if (cs / d.name).is_dir() and not d.is_symlink()] if xs.is_dir() and cs.is_dir() else []
        t.add(not copies, "Codex skills", xs, f"{len(copies)} COPIED skill(s), not links: " + ", ".join(d.name for d in copies[:5]) if copies else "no copied skills")
    else:
        t.add(None, "personal links", None, "not this person's own Mac")
    inbox_row(t, ctx)
    for f in ctx.machine.personal:
        if f.is_dir():
            capture_rows(t, f, hard_off=False)
    return t


def redact_row(t: Table, envp: Path, have: dict, want: dict) -> None:
    raw = have.get("COGNEE_CAPTURE_REDACT_PATTERNS")
    if raw is None:
        t.add(False, "PII redact patterns", envp, "missing")
        return
    try:
        pats = json.loads(raw)
        for p in pats:
            re.compile(p)
    except (ValueError, re.error) as e:
        t.add(False, "PII redact patterns", envp, f"does not parse: {type(e).__name__}")
        return
    ok = pats == json.loads(want["COGNEE_CAPTURE_REDACT_PATTERNS"])
    t.add(ok, "PII redact patterns", envp, f"{len(pats)} patterns parse and match 13.1" if ok else "parse, but differ from 13.1")


def key_check(t: Table, ctx, envp: Path, have: dict) -> None:
    name = "daily key not admin"
    if ctx.args.offline:
        t.add(None, name, envp, "offline")
        return
    key, base = os.environ.get("COGNEE_API_KEY") or have.get("COGNEE_API_KEY"), (os.environ.get("COGNEE_BASE_URL") or have.get("COGNEE_BASE_URL") or "").rstrip("/")
    if not key or not base:
        t.add(None, name, envp, "no key or base URL")
        return

    def get(path):
        req = urllib.request.Request(base + path, headers={"X-Api-Key": key, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read() or b"null")
    try:
        tenants = get("/api/v1/permissions/tenants/me") or []
        caps = []
        for ten in tenants:
            caps += (get(f"/api/v1/permissions/tenants/{ten['id']}/capabilities/me") or {}).get("capabilities") or []
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
        t.add(None, name, envp, f"could not ask Cognee ({type(e).__name__})")
        return
    admin = sorted({c for c in caps if ADMIN_CAP.search(str(c))})
    t.add(not admin, name, envp, f"admin-level capabilities: {', '.join(admin[:5])}" if admin else
          f"{len(caps)} capabilities in {len(tenants)} tenant(s), none admin-level")


def inbox_row(t: Table, ctx) -> None:
    url = ctx.machine.data.get("brain_inbox_url")
    if not url:
        t.add(None, "brain-inbox reachable", None, "not configured (brain_inbox_url)")
        return
    if ctx.args.offline:
        t.add(None, "brain-inbox reachable", None, "offline")
        return
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=3) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (urllib.error.URLError, OSError) as e:
        t.add(False, "brain-inbox reachable", None, f"not reachable ({type(e).__name__})")
        return
    t.add(code < 500, "brain-inbox reachable", None, f"HTTP {code}" + ("; login is checked per tool" if code < 500 else ""))


def capture_rows(t: Table, folder: Path, hard_off: bool) -> None:
    on = []
    for src, env in env_sources(folder):
        if "__invalid__" in env:
            on.append(f"{src.name} is not valid JSON")
        v = env.get("COGNEE_CAPTURE")
        if v is not None and v.strip().lower() not in FALSE:
            on.append(f"{src.name} sets COGNEE_CAPTURE={v}")
    if hard_off and (settings(folder).get("env") or {}).get("COGNEE_CAPTURE", "").lower() not in FALSE:
        on.append("hard-off: settings.local.json must say COGNEE_CAPTURE=false")
    t.add(not on, "capture off" + (" (hard-off)" if hard_off else ""), folder, "; ".join(on) if on else "off")


# ----------------------------------------------------------------- project ---
def project_table(ctx, p) -> Table:
    t = Table(f"project {p.slug} (brain {tilde(p.brain)})")
    check_mod = ctx.check
    targets = [x for x in p.targets() if x.path.is_dir()]
    for x in p.targets():
        if not x.path.is_dir():
            t.add(False, "folder exists", x.path, f"{x.kind} folder missing")
    # rules files
    for x in targets:
        if x.kind == "workspace" or not is_git(x.path):
            continue
        rep = Report()
        check_mod.check_rules_files(x.path, rep)
        tracked = git_out(x.path, "ls-files", "--error-unmatch", "AGENTS.md") is not None
        if (x.path / "AGENTS.md").exists() and not tracked:
            rep.err("AGENTS.md is not tracked in git")
        t.add(rep.ok, "rules files", x.path, "; ".join(rep.errors[:3]) if rep.errors else "AGENTS.md tracked, CLAUDE.md wrapper, size ok")
    # workspace rules link
    if p.workspace_rules and p.workspace and p.workspace.is_dir():
        src = p.brain / "schema" / "workspace-AGENTS.md"
        if not src.is_file():
            t.add(False, "workspace rules", src, "source file missing in the brain")
        else:
            copy_row(t, "workspace rules", p.workspace / "CLAUDE.md", src)
            if (p.workspace / "AGENTS.md").exists():
                copy_row(t, "workspace rules", p.workspace / "AGENTS.md", src)
    # dataset UUIDs + restricted
    ids, why = read_ids(p, ctx.datasets)
    restricted = (ctx.datasets or {}).get("restricted")
    for x in targets:
        if x.public:
            continue
        envs = {"settings.local.json": (settings(x.path).get("env") or {}).get(READ_IDS), ".envrc": parse_envrc(x.path / ".envrc").get(READ_IDS)}
        if ids is None:
            t.add(None, "dataset UUIDs", x.path, why)
        else:
            bad = [n for n, v in envs.items() if _ids(v) != ids]
            t.add(not bad, "dataset UUIDs", x.path, "differ from datasets.json in " + ", ".join(bad) if bad else "settings and .envrc = datasets.json")
        if not p.restricted:
            leaks = [n for n, v in envs.items() if restricted and restricted in (_ids(v) or [])]
            t.add(None if not restricted else not leaks, "restricted not read", x.path,
                  ("restricted UUID in " + ", ".join(leaks)) if leaks else ("no restricted UUID in datasets.json" if not restricted else "absent"))
    # capture
    for x in targets:
        capture_rows(t, x.path, p.hard_off)
    # guards + hooks
    perms, hooks = claude_permissions(p.hard_off), render_hooks("claude", p.hard_off)
    for x in targets:
        s = settings(x.path)
        miss = missing_permissions(s.get("permissions"), perms) + has_hooks(s.get("hooks"), hooks)
        t.add(not miss, "guards + hooks", x.path, f"{len(miss)} missing, e.g. {miss[0]}" if miss else
              f"{len(perms['deny'])} deny rules, {sum(len(v) for v in hooks.values())} hooks" + (" (hard-off)" if p.hard_off else ""))
    # brain copy state
    st = load_state(p.brain) if p.brain.is_dir() else None
    if st is None:
        t.add(None, "brain copy", p.brain / ".brain-state.json", "no .brain-state.json yet (sync.sh has not run)")
    else:
        probs = state_problems(st)
        t.add(not probs, "brain copy", p.brain / ".brain-state.json", "; ".join(probs) if probs else "fresh, nothing unpushed")
    old_paths_row(t, ctx, p, targets)
    return t


def _ids(v):
    try:
        return json.loads(v) if v else None
    except ValueError:
        return None


def scan_roots(ctx, targets) -> list[Path]:
    h = home()
    roots = [h / ".claude" / "CLAUDE.md", h / ".claude" / "settings.json", h / ".claude" / "skills", h / ".claude" / "agents",
             h / ".claude" / "hooks", h / ".codex" / "AGENTS.md", h / ".codex" / "hooks.json", h / ".codex" / "hooks",
             h / ".agents" / "skills", *ctx.extra_paths]
    for x in targets:
        if x.kind == "brain":
            continue                      # the brain itself: check.py --root does this (raw/ and log/ may name old paths)
        roots += [x.path / f for f in SCAN_FILES] + [x.path / d for d in SCAN_DIRS]
    return roots


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            yield Path(dirpath) / f


def old_paths_row(t: Table, ctx, p, targets) -> None:
    if not p.old_paths:
        t.add(None, "no old brain paths", None, "manifest lists no old_paths")
        return
    hits, seen = [], set()
    for root in scan_roots(ctx, targets):
        for f in iter_files(root):
            real = os.path.realpath(f)
            if real in seen:
                continue
            seen.add(real)
            try:
                if f.stat().st_size > MAX_SCAN_BYTES:
                    continue
                text = f.read_text(errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                for o in p.old_paths:
                    if ("brain/" + o) in line or (DISTINCTIVE.search(o) and o in line):
                        hits.append(f"{tilde(f)}:{i} '{o}'")
    t.add(not hits, "no old brain paths", None, f"{len(hits)} hit(s): " + "; ".join(hits[:3]) + (" …" if len(hits) > 3 else "")
          if hits else f"{len(p.old_paths)} old paths, none named in rules files, skills, hooks, workflows, scripts")


class Ctx:
    def __init__(self, args):
        self.args = args
        self.machine = load_machine(args.machine)
        self.setup = load_setup()
        dpath = Path(args.datasets) if args.datasets else self.machine.datasets_path()
        self.datasets = load_datasets(dpath)
        self.extra_paths = self.machine.extra_paths + [Path(os.path.expanduser(x)) for x in args.extra_path or []]
        self.check = _load_check()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--machine", help="machine file (default ~/.proviyaa-brain/machine.yaml)")
    ap.add_argument("--datasets", help="datasets.json (default <org_brain>/datasets.json)")
    ap.add_argument("--offline", action="store_true", help="skip the Cognee key check and the brain-inbox check")
    ap.add_argument("--extra-path", action="append", help="also scan this file or folder for old brain paths (repeatable)")
    args = ap.parse_args(argv)
    ctx = Ctx(args)
    tables = [machine_table(ctx)] + [project_table(ctx, p) for p in ctx.machine.projects.values()]
    for tb in tables:
        tb.print()
    bad = sum(1 for tb in tables for r in tb.rows if r[0] == BAD)
    print(f"\n{'FAILED: ' + str(bad) + ' check(s) to fix' if bad else 'OK: nothing to fix'} ({OK} ok, {BAD} fix, {NA} not checkable here)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
