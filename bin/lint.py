#!/usr/bin/env python3
"""lint.py: the weekly brain lint (plan 4.5, 12.5, 15.1). Read-only; reports, never edits.

Checks:
  due        pages past last_reviewed + review_every_days (or never reviewed), worst first
  drift      pages compiled from a code repo (`source: <repo>@<path>` or `<repo>:<path>`) whose source file changed
             since `source_sha` (needs --repo NAME=PATH for each code repo clone)
  orphans    wiki pages no other page, index or decision links to or names by ID
  missing    decision IDs (D-<P>-NNN) cited in code repos or PR text that have no file in decisions/
  questions  golden questions whose source sections changed since the last eval run (--since COMMIT): re-check

  lint.py --root BRAIN [--repo NAME=PATH ...] [--since COMMIT] [--json out.json] [--md out.md]
BRAIN may be a sub-folder of its repo (ContechOS: brain/); --since paths are then read relative to it.
Exit 0 always (the lint informs; the health page and owners act), unless --strict.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from brainlib import load_manifest, load_yaml, read, split_frontmatter, today  # noqa: E402

LINK = re.compile(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)")
DEC_ID = re.compile(r"\bD-[A-Z]{2,5}-\d{3}\b")


def pages(root: Path):
    for p in sorted((root / "wiki").rglob("*.md")):
        meta, body = split_frontmatter(read(p))
        if meta:
            yield p.relative_to(root).as_posix(), meta, body


def check_due(root: Path, now: dt.date) -> list[dict]:
    out = []
    for rel, meta, _ in pages(root):
        if meta.get("status") in ("superseded", "archived"):
            continue
        every = int(meta.get("review_every_days") or 90)
        last = meta.get("last_reviewed")
        try:
            due = dt.date.fromisoformat(str(last)) + dt.timedelta(days=every) if last else None
        except ValueError:
            due = None
        if due is None or due < now:
            out.append({"page": rel, "id": meta.get("id"), "owner": meta.get("owner"),
                        "overdue_days": None if due is None else (now - due).days})
    out.sort(key=lambda x: (x["overdue_days"] is not None, -(x["overdue_days"] or 0)))
    return out


def _split_source(src: str) -> tuple[str, str] | None:
    m = re.match(r"^([\w.-]+)[@:](.+)$", src.strip())
    return (m.group(1), m.group(2)) if m else None


def check_drift(root: Path, repos: dict[str, Path]) -> list[dict]:
    out = []
    for rel, meta, _ in pages(root):
        src, sha = meta.get("source"), meta.get("source_sha")
        if not src or not sha:
            continue
        for one in str(src).split(","):
            sp = _split_source(one)
            if not sp or sp[0] not in repos:
                continue
            repo, path = sp
            # :(top) = the source path is from the repo root, even when the clone path given is a sub-folder
            r = subprocess.run(["git", "-C", str(repos[repo]), "log", "-1", "--format=%H", "--", f":(top){path}"],
                               capture_output=True, text=True)
            head = r.stdout.strip()
            if not head:
                out.append({"page": rel, "source": one, "problem": "source path not found in the repo"})
                continue
            # source_sha may be a commit or a blob: compare both
            blob = subprocess.run(["git", "-C", str(repos[repo]), "rev-parse", f"HEAD:{path}"],
                                  capture_output=True, text=True).stdout.strip()
            if not (head.startswith(str(sha)) or blob.startswith(str(sha)) or str(sha).startswith(head[:7])):
                out.append({"page": rel, "source": one, "problem": f"changed since {str(sha)[:7]} (now {head[:7]})",
                            "owner": meta.get("owner")})
    return out


def check_orphans(root: Path) -> list[dict]:
    texts = {}
    for p in list(root.rglob("*.md")):
        if ".git" in p.parts or "raw" in p.relative_to(root).parts:
            continue
        texts[p.relative_to(root).as_posix()] = read(p)
    out = []
    for rel, meta, _ in pages(root):
        pid = str(meta.get("id") or "")
        name = Path(rel).name
        linked = False
        for other, t in texts.items():
            if other == rel:
                continue
            for target in LINK.findall(t):
                if (Path(other).parent / target).as_posix().endswith(rel) or target.endswith(rel) or target.endswith("/" + name) and rel.endswith(target.lstrip("./")):
                    linked = True
                    break
            if linked or (pid and re.search(r"(?<![\w-])" + re.escape(pid) + r"(?![\w-])", t)):
                linked = True
                break
        if not linked:
            out.append({"page": rel, "id": pid, "owner": meta.get("owner")})
    return out


def check_missing(root: Path, repos: dict[str, Path], prefix: str) -> list[dict]:
    have = {p.stem for p in (root / "decisions").glob("D-*.md")}
    out = {}
    for name, path in repos.items():
        r = subprocess.run(["git", "-C", str(path), "grep", "-I", "-o", "-E", r"D-[A-Z]{2,5}-[0-9]{3}"],
                           capture_output=True, text=True)
        for line in r.stdout.splitlines():
            f, _, did = line.rpartition(":")
            if did.startswith(f"D-{prefix}-") and did not in have:
                out.setdefault(did, []).append(f"{name}:{f}")
    return [{"id": k, "cited_in": v[:5]} for k, v in sorted(out.items())]


def check_questions(root: Path, since: str | None) -> list[dict]:
    if not since:
        return []
    # --relative: brain-relative paths when the brain is a sub-folder of its repo (ContechOS: brain/)
    r = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "--relative", f"{since}..HEAD"],
                       capture_output=True, text=True)
    changed = set(r.stdout.split())
    gq = load_yaml(root / "evals/golden-questions.yaml") or {}
    out = []
    for q in gq.get("questions") or []:
        hit = [s for s in q.get("sections") or [] if s.split("#")[0] in changed]
        if hit:
            out.append({"id": q["id"], "changed": hit})
    return out


def render_md(res: dict) -> str:
    L = [f"### Weekly lint: {res['project']} ({res['date']})", ""]
    for key, title in (("due", "Review due"), ("drift", "Source drift"), ("orphans", "Orphan pages"),
                       ("missing", "Decision IDs cited but missing"), ("questions", "Golden questions to re-check")):
        items = res[key]
        L.append(f"- **{title}:** {len(items)}")
        for it in items[:15]:
            L.append(f"  - `{it.get('page') or it.get('id')}` " + json.dumps({k: v for k, v in it.items() if k not in ('page',)},
                                                                              ensure_ascii=False))
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--repo", action="append", default=[], help="NAME=PATH of a code repo clone")
    ap.add_argument("--since")
    ap.add_argument("--today")
    ap.add_argument("--json")
    ap.add_argument("--md")
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    m = load_manifest(root)
    repos = {k: Path(v) for k, v in (x.split("=", 1) for x in a.repo)}
    now = dt.date.fromisoformat(a.today) if a.today else today()
    res = {"project": m.project, "date": now.isoformat(), "due": check_due(root, now), "drift": check_drift(root, repos),
           "orphans": check_orphans(root), "missing": check_missing(root, repos, m.prefix),
           "questions": check_questions(root, a.since)}
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=2, ensure_ascii=False))
    md = render_md(res)
    if a.md:
        Path(a.md).write_text(md)
    print(md)
    return 1 if a.strict and any(res[k] for k in ("drift", "missing")) else 0


if __name__ == "__main__":
    sys.exit(main())
