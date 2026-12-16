#!/usr/bin/env python3
"""render-digest.py: the generated brain digest inside a code repo's AGENTS.md (plan 5.1, 9.2, 12.4).

  render-digest.py --brain <brain dir> --repo <code repo dir> --areas a,b [--brain-hint ../onelocal-brain]
                   [--write | --check]

With neither flag it prints the block. --write puts it between the BRAIN-DIGEST markers in <repo>/AGENTS.md
(before the "## Brain Contract" heading when the markers are missing). --check exits 1 when the block is missing,
was edited by hand (digest-sha does not match), or is out of date against the brain.

The block is at most 3,072 bytes. It never holds access: leads content, stub text, superseded or rejected
decisions, and it refuses a brain whose manifest says restricted: true.
--access all is for a PUBLIC repo: only pages and decisions marked access: all.
A brain inside the code repo (ContechOS: --brain <repo>/brain) is found by itself: the hint defaults to that
sub-folder and "Made from brain commit" names the last commit that changed the brain folder, not HEAD.
Exit codes: 0 ok, 1 --check found a problem, 2 refused or bad input.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import load_lanes, load_manifest, read, scan_text, sha1, split_frontmatter  # noqa: E402

START, END = "<!-- BRAIN-DIGEST:start -->", "<!-- BRAIN-DIGEST:end -->"
MAX_BYTES = 3072
MAX_DECISIONS = 10
TITLE_MAX = 100
CONTRACT_HEADING = re.compile(r"^## Brain Contract\b", re.M)
COMMIT_LINE = re.compile(r"^(Made from brain commit )\S+(\.)$", re.M)
BLOCK = re.compile(re.escape(START) + r"\n(.*?)^digest-sha: ([0-9a-f]{40})\n" + re.escape(END), re.S | re.M)


class Refused(Exception):
    pass


def git_out(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def brain_repo_name(brain: Path, manifest_data: dict) -> str:
    if manifest_data.get("brain_repo"):
        return str(manifest_data["brain_repo"])
    url = git_out(brain, "remote", "get-url", "origin")
    m = re.search(r"[:/]([^/:@]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else brain.name


def collect(brain: Path, access: str = "team") -> tuple[dict, dict[str, int], list[dict], dict[str, list[str]]]:
    allowed = ("all",) if access == "all" else ("team", "all")
    manifest = load_manifest(brain)
    if manifest.restricted:
        raise Refused("this brain is restricted (manifest restricted: true); its content never goes into a code repo")
    counts: dict[str, int] = {}
    page_areas: dict[str, list[str]] = {}
    for p in sorted((brain / "wiki").rglob("*.md")):
        meta, _ = split_frontmatter(read(p))
        if not meta or meta.get("access", "team") not in allowed or meta.get("stub"):
            continue
        if meta.get("id"):
            page_areas[str(meta["id"])] = list(meta.get("areas") or [])
        if meta.get("lane") and meta.get("status") not in ("superseded", "archived"):
            counts[meta["lane"]] = counts.get(meta["lane"], 0) + 1
    decisions = []
    for p in sorted((brain / "decisions").glob("D-*.md")):
        meta, _ = split_frontmatter(read(p))
        if not meta or not usable_decision(meta, allowed):
            continue
        decisions.append(meta)
    return manifest.data, counts, decisions, page_areas


def usable_decision(meta: dict, allowed: tuple = ("team", "all")) -> bool:
    return (meta.get("status") == "accepted" and meta.get("access") in allowed and not meta.get("stub")
            and not meta.get("superseded_by") and not meta.get("valid_to"))


def rank(decisions: list[dict], areas: list[str], page_areas: dict[str, list[str]]) -> list[dict]:
    want = set(areas)

    def score(d: dict) -> int:
        own = set(d.get("areas") or [])
        affects = d.get("affects") or []
        affects = affects if isinstance(affects, list) else [affects]
        via = {a for x in affects for a in page_areas.get(str(x), [])}
        return 2 * len(want & own) + len(want & via)

    newest_first = sorted(decisions, key=lambda d: (str(d.get("decided_at") or d.get("valid_from") or ""), str(d.get("id"))), reverse=True)
    return sorted(newest_first, key=score, reverse=True)[:MAX_DECISIONS]


def default_hint(brain: Path, repo: Path | None) -> str:
    """The brain's path as seen from the code repo: a sub-folder of it (e.g. brain), else ../<brain folder>."""
    if repo is not None and brain.is_relative_to(repo) and brain != repo:
        return brain.relative_to(repo).as_posix()
    return f"../{brain.name}"


def render_body(brain: Path, areas: list[str], hint: str | None, access: str = "team", repo: Path | None = None) -> str:
    data, counts, decisions, page_areas = collect(brain, access)
    in_repo = git_out(brain, "rev-parse", "--show-prefix")   # "brain/" when the brain is a sub-folder of its repo
    hint = hint or default_hint(brain, repo)
    # a sub-folder brain shares its repo with code: name the last commit that changed the brain, not HEAD
    commit = (git_out(brain, "log", "-1", "--format=%h", "--abbrev=7", "--", ".") if in_repo
              else git_out(brain, "rev-parse", "--short=7", "HEAD")) or "none"
    lanes = list((load_lanes(brain).get("lanes") or {}).keys())
    lanes += sorted(k for k in counts if k not in lanes)
    state = "wiki/development/state.md" if (brain / "wiki/development/state.md").exists() else None
    rules = "wiki/rules/index.md" if (brain / "wiki/rules/index.md").exists() else None
    links = [f"`{hint}/index.md`"]
    if state:
        links.append(f"state `{hint}/{state}`")
    if rules:
        links.append(f"rules `{hint}/{rules}`")
    L = ["## Brain digest (GENERATED, do not edit)", "",
         f"Project brain: {brain_repo_name(brain, data)} (local copy usually at `{hint}`), project {data.get('project')}.",
         f"Made from brain commit {commit}.",
         "Read first: " + " · ".join(links) + ". Files beat this digest; it is a pointer, not a source of rules.", "",
         "Lanes (pages): " + " · ".join(f"{k} {counts.get(k, 0)}" for k in lanes), ""]
    picked = []
    for d in rank(decisions, areas, page_areas):
        title = re.sub(r"\s+", " ", str(d.get("title") or "")).strip()
        if scan_text(title):
            print(f"render-digest: skipped {d.get('id')}: its title trips the PII / secret / injection patterns", file=sys.stderr)
            continue
        if len(title) > TITLE_MAX:
            title = title[:TITLE_MAX - 1].rstrip() + "…"
        when = str(d.get("decided_at") or d.get("valid_from") or "")[:10]
        picked.append(f"- {d.get('id')} ({d.get('lane')}, {when}): {title}")
    area_txt = ", ".join(areas) if areas else "none given"
    scope = "accepted, public (access: all) only" if access == "all" else "accepted only"
    L.append(f"Decisions most relevant here (areas: {area_txt}; {scope}):")
    L += picked or ["- none yet"]
    L += ["", f"All decisions: `{hint}/decisions/index.md`.", ""]
    return "\n".join(L)


def make_block(body: str) -> str:
    return f"{START}\n{body}digest-sha: {sha1(body)}\n{END}"


def guard(block: str) -> None:
    size = len(block.encode("utf-8"))
    if size > MAX_BYTES:
        raise Refused(f"the digest is {size} bytes, over the {MAX_BYTES}-byte budget (plan 12.4)")
    hits = scan_text(block, kinds=("pii", "secret"))
    if hits:
        raise Refused(f"{len(hits)} PII / secret match(es) in the digest: " + ", ".join(f"{h.name} line {h.line}" for h in hits))


def without_commit(body: str) -> str:
    return COMMIT_LINE.sub(r"\1-\2", body)


def check(agents: Path, fresh_body: str) -> list[str]:
    if not agents.exists():
        return [f"{agents} is missing"]
    m = BLOCK.search(read(agents))
    if not m:
        return ["the BRAIN-DIGEST block is missing (or its markers / digest-sha line are broken)"]
    body, recorded = m.group(1), m.group(2)
    problems = []
    if sha1(body) != recorded:
        problems.append("the digest was edited by hand (digest-sha does not match its text); regenerate it with --write")
    if without_commit(body) != without_commit(fresh_body):
        problems.append("the digest is out of date against the brain; regenerate it with --write")
    return problems


def write(agents: Path, block: str) -> bool:
    if not agents.exists():
        raise Refused(f"{agents} does not exist; create the AGENTS.md first (plan 5.1)")
    text = read(agents)
    span = re.search(re.escape(START) + r".*?" + re.escape(END), text, re.S)
    if span:
        new = text[:span.start()] + block + text[span.end():]
    else:
        h = CONTRACT_HEADING.search(text)
        if h:
            new = text[:h.start()] + block + "\n\n" + text[h.start():]
        else:
            new = text.rstrip("\n") + "\n\n" + block + "\n"
    if new != text:
        agents.write_text(new, encoding="utf-8")
        return True
    return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--brain", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--areas", default="")
    ap.add_argument("--brain-hint", help="path to the brain as seen from the code repo (default: its sub-folder when "
                    "the brain lives inside --repo, e.g. brain; else ../<brain folder>)")
    ap.add_argument("--access", choices=("team", "all"), default="team",
                    help="all = a PUBLIC repo: only access: all pages and decisions (plan 9.2)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    brain = Path(args.brain).expanduser().resolve()
    repo = Path(args.repo).expanduser().resolve()
    agents = repo / "AGENTS.md"
    areas = [a.strip() for a in args.areas.split(",") if a.strip()]
    try:
        body = render_body(brain, areas, args.brain_hint, args.access, repo)
        block = make_block(body)
        guard(block)
        if args.check:
            problems = check(agents, body)
            for p in problems:
                print(f"render-digest: {p}")
            if not problems:
                print("render-digest: digest is current")
            return 1 if problems else 0
        if args.write:
            changed = write(agents, block)
            print(f"render-digest: {'updated' if changed else 'unchanged'} {agents} ({len(block.encode())} bytes)")
            return 0
        print(block)
        return 0
    except (Refused, SystemExit) as e:
        if isinstance(e, SystemExit) and not isinstance(e.code, str):
            raise
        print(f"render-digest: REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
