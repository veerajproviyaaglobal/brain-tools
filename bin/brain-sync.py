#!/usr/bin/env python3
"""brain-sync.py: git -> Cognee, self-healing (plan 11.2-11.5). Runs in brain-runner, never on a laptop.

  brain-sync.py --brain DIR --dataset-id UUID --ledger ledger/<dataset>.json [options]

The seven mechanics:
  1 ledger moves only on full success      2 one run at a time (runner concurrency group)
  3 add, then forget                       4 poll cognify, retries, fail on error
  5 --reconcile: compare the live dataset (content hashes) with git HEAD, repair, report the drift count
  6 failure -> non-zero exit (the runner opens a brain-sync-failed issue)
  7 exact matching: forget only data_ids recorded for (or hashed from) items no longer wanted
Safety caps: a run that would forget > --max-forget-files files or > 20% of items, or whose range changed the
manifest, stops before forgetting unless --allow-big (a hand-started run from the runner).
--brain may be a sub-folder of its git repo (ContechOS: <clone>/brain): found by itself, only that folder is
exported and synced, paths stay brain-relative, and held / --commit still name the repo's commits.
Options: --commit SHA (default HEAD) --held held.json --dry-run --reconcile --key-env NAME --improve
         --summary FILE (markdown run summary)  --project-check-skip (do not run check.py first)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import (  # noqa: E402
    Manifest, git, header_line, load_manifest, md5, read, split_frontmatter, split_sections, superseded_stub,
    tags_for, utc_iso,
)

BIN = Path(__file__).resolve().parent
BATCH = 20


class SyncError(RuntimeError):
    pass


# ------------------------------------------------------------- desired ---
def item_filename(key: str) -> str:
    """Cognee names an item from its file name (extension dropped). Keep it unique and readable."""
    safe = key.replace("/", "__").replace("#", "__")
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in safe)[:180] + ".md"


def last_change(repo: Path | None, commit: str) -> dict[str, str]:
    """file -> the last commit (at or before `commit`) that changed it. The header line names this commit, not the
    sync commit, so an unchanged section keeps the same text and hash and is never re-added (plan 11.3, win 3)."""
    if repo is None:
        return {}
    out: dict[str, str] = {}
    cur = None
    # --relative: paths relative to the brain folder, and only files inside it (a no-op for a root brain)
    for line in git(repo, "log", "--format=%x00%H", "--name-only", "--relative", commit).splitlines():
        if line.startswith("\x00"):
            cur = line[1:]
        elif line.strip() and cur and line not in out:
            out[line] = cur
    return out


def desired_items(root: Path, commit: str, repo: Path | None = None) -> dict[str, dict]:
    """Every item the manifest allows at this tree: key -> {text, hash, tags, file}."""
    m: Manifest = load_manifest(root)
    changed_in = last_change(repo, commit)
    out: dict[str, dict] = {}
    for rel in m.files():
        rule = m.rule(rel) or {}
        text = read(root / rel)
        meta, body = split_frontmatter(text)
        meta = dict(meta or {})
        if meta.get("ingest") is False:
            continue
        doc_type = rule.get("doc_type") or meta.get("doc_type")
        if rule.get("areas") and not meta.get("areas"):
            meta["areas"] = list(rule["areas"])
        project = meta.get("project") or m.project
        if m.restricted and project == "restricted":
            project = "restricted"
        if rel.startswith("decisions/D-"):
            st = meta.get("status")
            if meta.get("stub") or st in ("rejected", "proposed"):
                continue  # stubs carry no content; rejected/proposed never reach -brain (plan 7.1)
            if st == "superseded":
                t = superseded_stub(meta, rel, project, changed_in.get(rel, commit))
                key = f"{rel}#stub"
                out[key] = {"text": t, "hash": md5(t), "file": item_filename(key),
                            "tags": tags_for({**meta, "status": "superseded"}, project, rel, "decision")}
                continue
        if not meta:
            meta = {"status": "canonical", "access": "team"}
        is_rule = doc_type == "rule"
        for sec in split_sections(rel, body, m.data.get("rule_prefixes") or [], is_rule):
            if not "\n".join(sec.text.splitlines()[1:]).strip() and sec.anchor != "summary":
                continue  # a heading with nothing under it carries no knowledge
            dt = "summary" if sec.anchor == "summary" and rel.startswith("wiki/") else doc_type
            t = header_line(meta, sec, project, changed_in.get(rel, commit), dt) + "\n" + sec.text
            out[sec.key] = {"text": t, "hash": md5(t), "file": item_filename(sec.key),
                            "tags": tags_for(meta, project, rel, dt)}
    return out


def export_tree(repo: Path, commit: str, dest: Path) -> None:
    """git archive <commit> into dest: the exact tree of a clean commit, never the working copy. Run from a brain
    sub-folder, git archives only that folder, at the root of dest."""
    with tempfile.TemporaryFile() as tf:
        subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", commit], stdout=tf, check=True)
        tf.seek(0)
        with tarfile.open(fileobj=tf) as t:
            t.extractall(dest, filter="data")


def last_clean_commit(repo: Path, head: str, since: str | None, held: set[str]) -> str:
    """The newest commit in since..head with no held commit at or before it (plan 11.2: held commits stay out)."""
    if not held:
        return head
    rng = f"{since}..{head}" if since else head
    revs = git(repo, "rev-list", "--reverse", rng).split()
    clean = since
    for r in revs:
        if r in held:
            break
        clean = r
    if clean is None:
        raise SyncError("every new commit is held by the audit job; nothing clean to sync")
    return clean


def manifest_changed(repo: Path, since: str | None, commit: str) -> bool:
    if not since:
        return False
    try:
        out = git(repo, "diff", "--name-only", f"{since}..{commit}", "--", "schema/brain.manifest.yaml")
    except RuntimeError:
        return True
    return bool(out.strip())


# ---------------------------------------------------------------- plan ---
def check_failure_text(out: str, warn_tail: int = 5) -> str:
    """check.py prints warnings first and errors last; put the FAILED/error lines first so a cut keeps them."""
    lines = out.splitlines()
    errors = [ln for ln in lines if ln.startswith("FAILED:") or ln.startswith("  error")]
    warns = [ln for ln in lines if ln.startswith("  warn")]
    text = "\n".join(errors or lines[-20:])
    if warns:
        text += f"\n({len(warns)} warning(s), last {min(warn_tail, len(warns))}:)\n" + "\n".join(warns[-warn_tail:])
    return text


def plan(desired: dict, ledger_items: dict, live: list[dict] | None) -> dict:
    """What to add and what to forget. live (reconcile) = the dataset's real items; else trust the ledger."""
    want_hash = {v["hash"]: k for k, v in desired.items()}
    if live is not None:
        have = {}
        for it in live:
            have.setdefault(it.get("contentHash"), []).append(it["id"])
        add = [k for k, v in desired.items() if v["hash"] not in have]
        forget = []
        for h, ids in have.items():
            if h not in want_hash:
                forget.extend(ids)
            elif len(ids) > 1:
                forget.extend(ids[1:])  # duplicates of a wanted item
        return {"add": add, "forget": forget, "drift": len(add) + len(forget)}
    add = [k for k, v in desired.items() if ledger_items.get(k, {}).get("hash") != v["hash"]]
    forget = [ledger_items[k]["data_id"] for k in ledger_items
              if k not in desired or ledger_items[k].get("hash") != desired[k]["hash"]]
    return {"add": add, "forget": [f for f in forget if f], "drift": None}


def files_of(keys) -> set[str]:
    return {k.split("#")[0] for k in keys}


# ----------------------------------------------------------------- run ---
def run(a) -> dict:
    repo = Path(a.brain).resolve()
    ledger_path = Path(a.ledger)
    ledger = json.loads(read(ledger_path)) if ledger_path.exists() else {"commit": None, "items": {}}
    held = set(json.loads(read(Path(a.held)))["held"]) if a.held and Path(a.held).exists() else set()
    head = a.commit or git(repo, "rev-parse", "HEAD").strip()
    commit = last_clean_commit(repo, head, ledger.get("commit"), held)
    prefix = git(repo, "rev-parse", "--show-prefix").strip().rstrip("/")
    name = f"{Path(git(repo, 'rev-parse', '--show-toplevel').strip()).name}/{prefix}" if prefix else repo.name
    summary = {"repo": name, "dataset": a.dataset_id, "from": ledger.get("commit"), "to": commit,
               "head": head, "held_skipped": head != commit, "started": utc_iso()}
    with tempfile.TemporaryDirectory() as td:
        tree = Path(td) / "tree"
        tree.mkdir()
        export_tree(repo, commit, tree)
        if not a.project_check_skip:
            r = subprocess.run([sys.executable, str(BIN / "check.py"), "--root", str(tree), "--no-write", "--quiet"],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise SyncError("check.py failed on the commit to sync; nothing synced:\n" + check_failure_text(r.stdout))
        desired = desired_items(tree, commit, repo)
    summary["desired_items"] = len(desired)
    client = None if a.dry_run and not a.reconcile else _client(a)
    live = client.data(a.dataset_id) if a.reconcile else None
    p = plan(desired, ledger.get("items", {}), live)
    summary.update({"add": len(p["add"]), "forget": len(p["forget"]), "drift": p["drift"]})
    # safety caps (plan 11.5)
    n_items = max(len(ledger.get("items", {})), len(live or []), 1)
    forget_files = files_of(k for k, v in ledger.get("items", {}).items() if v.get("data_id") in set(p["forget"]))
    big = (len(forget_files) > a.max_forget_files or len(p["forget"]) > 0.2 * n_items) and ledger.get("items")
    if not a.allow_big and (big or manifest_changed(repo, ledger.get("commit"), commit)):
        summary["stopped"] = "safety cap: too many forgets or the manifest changed; start a big run by hand (--allow-big) or rebuild-and-swap"
        if not a.dry_run:
            raise SyncError(summary["stopped"])
    if a.dry_run:
        summary["add_keys"] = p["add"][:200]
        summary["forget_ids"] = p["forget"][:200]
        return summary
    # 3. add first
    by_tags: dict[tuple, list] = {}
    for k in p["add"]:
        by_tags.setdefault(tuple(desired[k]["tags"]), []).append(k)
    added = 0
    for tags, keys in by_tags.items():
        for i in range(0, len(keys), BATCH):
            chunk = keys[i:i + BATCH]
            client.add(a.dataset_id, [(desired[k]["file"], desired[k]["text"]) for k in chunk], list(tags))
            added += len(chunk)
    # 4. cognify and wait
    if added:
        client.cognify(a.dataset_id, ontology_key=a.ontology_key)
        summary["cognify"] = client.wait(a.dataset_id, timeout_s=a.timeout)
    # map data_ids by content hash from the live listing (exact, no names guessed)
    live_after = client.data(a.dataset_id)
    by_hash = {}
    for it in live_after:
        by_hash.setdefault(it.get("contentHash"), it["id"])
    missing = [k for k in desired if desired[k]["hash"] not in by_hash]
    if missing:
        raise SyncError(f"{len(missing)} item(s) not visible after add (e.g. {missing[0]}); ledger not moved")
    # 5. then forget old versions (never a dataset delete; exact ids only)
    keep_ids = {by_hash[desired[k]["hash"]] for k in desired}
    forgotten = 0
    for data_id in p["forget"]:
        if data_id in keep_ids:
            continue
        client.forget_item(a.dataset_id, data_id)
        forgotten += 1
    summary["forgotten"] = forgotten
    if a.improve:
        client.improve(a.dataset_id)
        summary["improve"] = "done"
    # 1. ledger moves only now
    ledger = {"commit": commit, "dataset": a.dataset_id, "synced_at": utc_iso(),
              "items": {k: {"hash": desired[k]["hash"], "data_id": by_hash[desired[k]["hash"]]} for k in desired}}
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps(ledger, indent=1, sort_keys=True) + "\n")
    summary["finished"] = utc_iso()
    return summary


def _client(a):
    from cognee import Cognee
    return Cognee(key_env=a.key_env)


def render_summary(s: dict) -> str:
    lines = [f"### brain-sync {s.get('repo')} → {s.get('dataset')}", "",
             f"- commits: `{(s.get('from') or 'none')[:7]}` → `{s.get('to', '')[:7]}` (head `{s.get('head', '')[:7]}`)"
             + (" — **held commits skipped**" if s.get("held_skipped") else ""),
             f"- items wanted: {s.get('desired_items')}; added: {s.get('add')}; forgotten: {s.get('forgotten', 0)}"
             + (f"; **drift: {s['drift']}**" if s.get("drift") is not None else "")]
    if s.get("stopped"):
        lines.append(f"- STOPPED: {s['stopped']}")
    if s.get("error"):
        lines.append(f"- FAILED: {s['error']}")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", required=True)
    ap.add_argument("--dataset-id", required=True)
    ap.add_argument("--ledger", required=True)
    ap.add_argument("--commit")
    ap.add_argument("--held")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reconcile", action="store_true")
    ap.add_argument("--allow-big", action="store_true")
    ap.add_argument("--improve", action="store_true")
    ap.add_argument("--max-forget-files", type=int, default=10)
    ap.add_argument("--key-env", default="COGNEE_API_KEY")
    ap.add_argument("--ontology-key", default=None)
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--summary")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--project-check-skip", action="store_true")
    a = ap.parse_args(argv)
    try:
        s = run(a)
        code = 0
    except Exception as e:  # noqa: BLE001 - any failure fails the job (mechanic 6)
        s = {"repo": Path(a.brain).name, "dataset": a.dataset_id, "error": str(e)[:1500]}
        code = 1
    text = render_summary(s)
    if a.summary:
        with open(a.summary, "a", encoding="utf-8") as f:
            f.write(text)
    print(json.dumps(s, indent=1) if a.json else text)
    return code


if __name__ == "__main__":
    sys.exit(main())
