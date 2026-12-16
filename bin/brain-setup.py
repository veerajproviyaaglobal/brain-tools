#!/usr/bin/env python3
"""brain-setup: one setup for every Mac and account (plan 8.1). Idempotent; backs up before every write; never
prints a key.

  brain-setup.py                 dry run (the default): prints the plan, writes nothing
  brain-setup.py --apply         does it
  brain-setup.py --only 3,hooks  only these steps (number or name)

Steps:
  1 key          ~/.cognee/.env: the plan 13.1 block, chmod 600; asks for your daily key (hidden) only if missing
  2 plugins      PRINTS the Cognee plugin install commands (they need your login); checks the pinned version
  3 project-env  per folder: .claude/settings.local.json "env" (merged) + .envrc block, from datasets.json;
                 .envrc, .brain-state.json, settings.local.json kept out of git via .git/info/exclude
  4 mcp          PRINTS the MCP commands for Cognee and brain-inbox (they need your login)
  5 links        own Mac only: Codex global rules and skills become links to the Claude ones
  6 hooks        schema/hooks.yaml → each folder's .claude/settings.local.json and ~/.codex/hooks.json
  7 git          git user.name/email (+ SSH signing if your key exists) per repo; the never-do guards
                 (schema/never-do.yaml) → permissions in settings.local.json and ~/.codex/rules/proviyaa-brain.rules
  8 workspace    One Local workspace CLAUDE.md (and AGENTS.md if there) → link to <brain>/schema/workspace-AGENTS.md
  9 doctor       runs brain-doctor

Inputs: ~/.proviyaa-brain/machine.yaml (format: brain-tools/schema/machine.example.yaml) and org-brain datasets.json.
Backups: ~/.proviyaa-brain/backups/<UTC time>/<the file's full path>.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import Report  # noqa: E402
from setuplib import (  # noqa: E402
    CODEX_RULES_NAME, ENVRC_END, ENVRC_START, GLOBAL_END, GLOBAL_START, READ_IDS, brain_home, claude_permissions,
    claude_plugin_version, codex_plugin_version, codex_rules_text, env_for, envrc_block, git_exclude_path, git_out,
    global_block, global_values, home, is_git, load_datasets, load_json_file, load_machine, load_setup, merge_hooks,
    merge_permissions, parse_env_text, parse_envrc, render_hooks, replace_block, Target,
)

STEPS = ["key", "plugins", "project-env", "mcp", "links", "hooks", "git", "workspace", "doctor"]
MACHINE_HEADER = "# Machine values (kept by brain-setup; the key is never printed)"


def interactive() -> bool:
    return sys.stdin.isatty()


def ask_secret(prompt: str) -> str:
    return getpass.getpass(prompt)


def ask(prompt: str) -> str:
    return input(prompt)


def tilde(p) -> str:
    s, h = str(p), str(home())
    return "~" + s[len(h):] if s == h or s.startswith(h + os.sep) else s


# ------------------------------------------------------------------ writer ---
class Writer:
    """Every write goes through here: compare first, back up, then write. Dry run only prints."""

    def __init__(self, dry: bool):
        self.dry = dry
        self.changes: list[str] = []
        self.stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._root: Path | None = None

    def backup_root(self) -> Path:
        if self._root is None:
            root = brain_home() / "backups" / self.stamp
            n = 1
            while root.exists():
                root, n = brain_home() / "backups" / f"{self.stamp}-{n}", n + 1
            root.mkdir(parents=True, mode=0o700)
            os.chmod(brain_home() / "backups", 0o700)
            self._root = root
        return self._root

    def _backup(self, path: Path) -> None:
        if not (path.exists() or path.is_symlink()):
            return
        dest = self.backup_root() / str(path).lstrip(os.sep)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            os.symlink(os.readlink(path), dest)
        elif path.is_dir():
            shutil.copytree(path, dest, symlinks=True)
        else:
            shutil.copy2(path, dest)

    def _note(self, verb: str, path: Path, why: str = "") -> None:
        line = f"{'would ' if self.dry else ''}{verb} {tilde(path)}" + (f"  ({why})" if why else "")
        self.changes.append(line)
        print("    " + line)

    def text(self, path: Path, new: str, mode: int | None = None, why: str = "") -> None:
        old = path.read_text() if path.is_file() else None
        if old == new:
            if mode is not None and (path.stat().st_mode & 0o777) != mode:
                self._note(f"chmod {mode:o}", path)
                if not self.dry:
                    os.chmod(path, mode)
            return
        self._note("write" if old is not None else "create", path, why)
        if self.dry:
            return
        self._backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode is not None and old is None:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            os.close(fd)
        path.write_text(new)
        if mode is not None:
            os.chmod(path, mode)

    def json(self, path: Path, obj: dict, why: str = "") -> None:
        if path.is_file() and load_json_file(path) == obj:
            return
        self.text(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n", why=why)

    def link(self, path: Path, target: Path, why: str = "") -> None:
        if path.is_symlink() and os.readlink(path) == str(target):
            return
        self._note("link", path, f"→ {tilde(target)}" + (f"; {why}" if why else ""))
        if self.dry:
            return
        self._backup(path)
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, path)

    def git_config(self, repo: Path, key: str, value: str) -> None:
        cur = git_out(repo, "config", "--local", "--get", key)
        if cur == value:
            return
        self._note("git config", repo, f"{key} = {value}")
        if self.dry:
            return
        log = self.backup_root() / "git-config-before.txt"
        with log.open("a") as f:
            f.write(f"{repo}\t{key}\t{'' if cur is None else cur}\n")
        subprocess.run(["git", "-C", str(repo), "config", "--local", key, value], check=True)


# ------------------------------------------------------------------- steps ---
class Ctx:
    def __init__(self, args):
        self.args = args
        self.machine = load_machine(args.machine)
        self.setup = load_setup()
        dpath = Path(args.datasets) if args.datasets else self.machine.datasets_path()
        self.datasets_path = dpath
        self.datasets = load_datasets(dpath)
        self.w = Writer(not args.apply)
        self.report = Report()

    def targets(self):
        """(project, target) for every folder that exists; a missing folder is reported once."""
        for p in self.machine.projects.values():
            for t in p.targets():
                if t.path.is_dir():
                    yield p, t
                else:
                    msg = f"{p.slug}: folder {tilde(t.path)} does not exist; skipped"
                    if msg not in self.report.warnings:
                        self.report.warn(msg)


def settings_path(folder: Path) -> Path:
    return folder / ".claude" / "settings.local.json"


def load_settings(ctx: Ctx, folder: Path) -> dict | None:
    try:
        return load_json_file(settings_path(folder))
    except ValueError as e:
        ctx.report.err(f"{tilde(settings_path(folder))} is not valid JSON, left alone: {e}")
        return None


def step_key(ctx: Ctx) -> None:
    envp = home() / ".cognee" / ".env"
    old = envp.read_text() if envp.is_file() else ""
    vals = parse_env_text(old)
    block_keys = set(global_values())
    rest = replace_block(old, GLOBAL_START, GLOBAL_END, "")
    kept = [ln for ln in rest.splitlines() if ln.strip() != MACHINE_HEADER
            and not (parse_env_text(ln).keys() & block_keys)]
    while kept and not kept[0].strip():
        kept.pop(0)
    added = []
    if not vals.get("COGNEE_BASE_URL"):
        if ctx.w.dry or not interactive():
            print("    COGNEE_BASE_URL is missing: run `brain-setup --apply --only key` in a terminal to enter it")
        else:
            url = ask("Cognee base URL (https://…, from the lead): ").strip()
            if url:
                added.append(f"COGNEE_BASE_URL={url}")
    if not vals.get("COGNEE_API_KEY"):
        if ctx.w.dry:
            print("    would ask for your daily Cognee key (hidden input; read-only key, never an admin login)")
        elif not interactive():
            ctx.report.warn("no daily Cognee key in ~/.cognee/.env and no terminal to ask: run `brain-setup --apply --only key`")
        else:
            key = ask_secret("Your daily Cognee key (read-only; hidden, not echoed): ").strip()
            if key:
                added.append(f"COGNEE_API_KEY={key}")
    machine = kept + added
    new = global_block() + (("\n" + MACHINE_HEADER + "\n" + "\n".join(machine) + "\n") if machine else "")
    if not ctx.w.dry:
        (home() / ".cognee").mkdir(mode=0o700, exist_ok=True)
    ctx.w.text(envp, new, mode=0o600, why="plan 13.1 block; machine values kept; contents never printed")


def step_plugins(ctx: Ctx) -> None:
    c, x = ctx.setup["plugins"]["claude"], ctx.setup["plugins"]["codex"]
    have_c, have_x = claude_plugin_version(ctx.setup), codex_plugin_version(ctx.setup)
    print(f"    Claude Code plugin {c['name']}: installed {have_c or 'none'}, pinned {c['pinned']}")
    if have_c != c["pinned"]:
        print("    Run yourself (needs your Claude login):")
        print(f"      claude plugin marketplace add {c['marketplace_repo']}")
        print(f"      claude plugin install {c['name']}@{c['marketplace']}")
        print(f"      then check: brain-doctor shows the plugin at {c['pinned']} (Claude Code installs the marketplace's "
              "current version; if it is not the pin, tell the lead)")
    print(f"    Codex plugin {x['name']}: installed {have_x or 'none'}, pinned {x['pinned'] or 'not set yet'}")
    if not have_x or (x["pinned"] and have_x != x["pinned"]):
        print("    Run yourself, in ~/.codex/config.toml (assumed format, copied from this Mac's config):")
        print(f"      [marketplaces.{x['marketplace']}]  source_type = \"git\"  "
              f"source = \"https://github.com/{x['marketplace_repo']}.git\"  ref = \"{x['pinned'] or '<pinned tag>'}\"")
        print(f"      [plugins.\"{x['name']}@{x['marketplace']}\"]  enabled = true")


def step_project_env(ctx: Ctx) -> None:
    skipped = set()
    folders = [(p, t) for p, t in ctx.targets()]
    folders += [(None, Target(f, "personal")) for f in ctx.machine.personal if f.is_dir()]
    for p, t in folders:
        env, why = env_for(p, t, ctx.datasets, ctx.setup)
        if why and p and p.slug not in skipped:
            skipped.add(p.slug)
            print(f"    {p.slug}: dataset step skipped ({why}; {tilde(ctx.datasets_path) if ctx.datasets_path else 'no path'}). "
                  "Capture-off and recall settings are still written; re-run after the UUIDs are in datasets.json")
        data = load_settings(ctx, t.path)
        if data is None:
            continue
        cur = dict(data.get("env") or {})
        if why and READ_IDS in cur:
            env[READ_IDS] = cur[READ_IDS]          # leave an existing read list alone until real UUIDs exist
        data["env"] = {**cur, **env}
        ctx.w.json(settings_path(t.path), data, "env block, plan 13.2")
        envrc = t.path / ".envrc"
        old = envrc.read_text() if envrc.is_file() else ""
        if why and READ_IDS not in env and READ_IDS in parse_envrc(envrc):
            env[READ_IDS] = parse_envrc(envrc)[READ_IDS]
        ctx.w.text(envrc, replace_block(old, ENVRC_START, ENVRC_END, envrc_block(env)), why="same values for Codex / any CLI (direnv)")
        if is_git(t.path):
            ex = git_exclude_path(t.path)
            text = ex.read_text() if ex.is_file() else ""
            missing = [x for x in ctx.setup["git_exclude"] if x not in text.splitlines()]
            if missing:
                add = ("" if not text or text.endswith("\n") else "\n") + "# proviyaa-brain (brain-setup)\n" + "\n".join(missing) + "\n"
                ctx.w.text(ex, text + add, why="keep generated files out of git: " + ", ".join(missing))


def step_mcp(ctx: Ctx) -> None:
    m = ctx.machine.data
    cog = m.get("cognee_mcp_url") or "<cognee-mcp-url: plan 13.4, test first (Q6)>"
    base = (m.get("brain_inbox_url") or "").rstrip("/")
    # the MCP endpoint is <base>/mcp; machine.yaml keeps the bare deployment address
    inbox = (base if base.endswith("/mcp") else base + "/mcp") if base else "<brain-inbox-url: not deployed yet>"
    print("    Run yourself (each needs your login, OAuth in the browser):")
    print(f"      claude mcp add --scope user --transport http cognee {cog}")
    print(f"      claude mcp add --scope user --transport http brain-inbox {inbox}")
    print("      Codex, in ~/.codex/config.toml:")
    print(f"        [mcp_servers.cognee]       url = \"{cog}\"")
    print(f"        [mcp_servers.brain-inbox]  url = \"{inbox}\"")
    print("      codex mcp login cognee && codex mcp login brain-inbox")
    print("    Sign in to Cognee as your VIEW-ONLY user; turn the remember and forget tools off where the client allows.")


def step_links(ctx: Ctx) -> None:
    if not ctx.machine.own_mac:
        print("    skipped: not this person's own Mac (person.own_mac is false)")
        return
    h = home()
    src = h / ".claude" / "CLAUDE.md"
    if (h / ".codex").is_dir() and src.is_file():
        ctx.w.link(h / ".codex" / "AGENTS.md", src, "Codex global rules = the Claude global rules")
    cs, xs = h / ".claude" / "skills", h / ".agents" / "skills"
    if cs.is_dir() and xs.is_dir():
        for d in sorted(xs.iterdir()):
            if (cs / d.name).is_dir():
                ctx.w.link(d, cs / d.name, "Codex skill copy → the Claude skill")
    print("    Do yourself: in the Codex app settings, turn off \"import from Claude\" (no file setting is known for it).")


def step_hooks(ctx: Ctx) -> None:
    for p, t in ctx.targets():
        data = load_settings(ctx, t.path)
        if data is None:
            continue
        hooks = merge_hooks(data.get("hooks"), render_hooks("claude", p.hard_off))
        ctx.w.json(settings_path(t.path), {**data, "hooks": hooks}, "hooks from schema/hooks.yaml")
    cx = home() / ".codex"
    if cx.is_dir():
        hp = cx / "hooks.json"
        try:
            data = load_json_file(hp)
        except ValueError as e:
            ctx.report.err(f"{tilde(hp)} is not valid JSON, left alone: {e}")
            return
        ctx.w.json(hp, {**data, "hooks": merge_hooks(data.get("hooks"), render_hooks("codex"))}, "hooks from schema/hooks.yaml")
        print("    Do yourself: open Codex once and trust the changed hooks (Codex trusts each hook by hash).")


def step_git(ctx: Ctx) -> None:
    person = ctx.machine.person
    key = Path(os.path.expanduser(person["signing_key"])) if person.get("signing_key") else None
    for p, t in ctx.targets():
        data = load_settings(ctx, t.path)
        if data is not None:
            perms = merge_permissions(data.get("permissions"), claude_permissions(p.hard_off))
            ctx.w.json(settings_path(t.path), {**data, "permissions": perms}, "never-do guards, plan 14.3 rows 1, 4, 8")
        if not is_git(t.path):
            continue
        if not (p.git_name and p.git_email):
            ctx.report.warn(f"{p.slug}: no git_name / git_email in machine.yaml; git identity not set")
        else:
            ctx.w.git_config(t.path, "user.name", p.git_name)
            ctx.w.git_config(t.path, "user.email", p.git_email)
        if key and key.is_file():
            ctx.w.git_config(t.path, "gpg.format", "ssh")
            ctx.w.git_config(t.path, "user.signingkey", str(key))
            ctx.w.git_config(t.path, "commit.gpgsign", "true")
    if key and key.is_file():
        print("    Ask the lead to add your allowed_signers line (public key only):")
        print(f"      {person.get('git_email')} namespaces=\"git\" {key.read_text().strip()}")
    elif key:
        print(f"    signing key {tilde(key)} not found: SSH signing not set (make one with ssh-keygen -t ed25519)")
    cx = home() / ".codex"
    if cx.is_dir():
        ctx.w.text(cx / "rules" / CODEX_RULES_NAME, codex_rules_text(), why="never-do guards as Codex prefix rules")


def step_workspace(ctx: Ctx) -> None:
    done = False
    for p in ctx.machine.projects.values():
        if not (p.workspace_rules and p.workspace):
            continue
        done = True
        src = p.brain / "schema" / "workspace-AGENTS.md"
        if not src.is_file():
            ctx.report.warn(f"{p.slug}: {tilde(src)} does not exist yet; workspace link not made")
            continue
        if not p.workspace.is_dir():
            ctx.report.warn(f"{p.slug}: workspace {tilde(p.workspace)} does not exist; skipped")
            continue
        ctx.w.link(p.workspace / "CLAUDE.md", src, "workspace rules live in the brain (git)")
        agents = p.workspace / "AGENTS.md"
        if agents.exists() or agents.is_symlink():
            ctx.w.link(agents, src, "same file for Codex")
    if not done:
        print("    no project with workspace_rules: true")


def step_doctor(ctx: Ctx) -> int:
    spec = importlib.util.spec_from_file_location("brain_doctor", Path(__file__).resolve().parent / "brain-doctor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    argv = ["--machine", str(ctx.machine.path)]
    if ctx.args.datasets:
        argv += ["--datasets", str(ctx.args.datasets)]
    if ctx.args.offline:
        argv.append("--offline")
    return mod.main(argv)


RUN = {"key": step_key, "plugins": step_plugins, "project-env": step_project_env, "mcp": step_mcp, "links": step_links,
       "hooks": step_hooks, "git": step_git, "workspace": step_workspace}


def parse_only(value: str | None) -> list[str]:
    if not value:
        return STEPS
    out = []
    for part in value.replace(" ", "").split(","):
        name = STEPS[int(part) - 1] if part.isdigit() and 1 <= int(part) <= len(STEPS) else part
        if name not in STEPS:
            raise SystemExit(f"unknown step '{part}'; steps: " + ", ".join(f"{i}={s}" for i, s in enumerate(STEPS, 1)))
        out.append(name)
    return [s for s in STEPS if s in out]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    mode.add_argument("--dry-run", action="store_true", help="print the plan only (the default)")
    ap.add_argument("--only", help="comma list of steps, by number or name")
    ap.add_argument("--machine", help="machine file (default ~/.proviyaa-brain/machine.yaml)")
    ap.add_argument("--datasets", help="datasets.json (default <org_brain>/datasets.json from machine.yaml)")
    ap.add_argument("--offline", action="store_true", help="doctor: skip network checks")
    args = ap.parse_args(argv)
    ctx = Ctx(args)
    steps = parse_only(args.only)
    print(f"brain-setup {'(DRY RUN: nothing is written; add --apply to do it)' if ctx.w.dry else '(applying)'}")
    rc = 0
    for name in steps:
        if name == "doctor":
            continue
        print(f"[{STEPS.index(name) + 1}] {name}")
        RUN[name](ctx)
    print(f"\n{len(ctx.w.changes)} change(s){' planned' if ctx.w.dry else ''}." +
          (f" Backups: {tilde(ctx.w._root)}" if ctx.w._root else ""))
    ctx.report.print("brain-setup")
    if not ctx.report.ok:
        rc = 1
    if "doctor" in steps:
        print("\n[9] doctor")
        drc = step_doctor(ctx)
        if not ctx.w.dry:
            rc = rc or drc
    return rc


if __name__ == "__main__":
    sys.exit(main())
