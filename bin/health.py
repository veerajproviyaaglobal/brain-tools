#!/usr/bin/env python3
"""health.py: build BRAIN-HEALTH.md from the runner's job results (plan 15.1). Read-only on inputs.

Reads a folder of JSON results written by the jobs, named <brain>.<kind>.json:
  sync / reconcile   brain-sync.py --json      (drift, add/forget, errors, held commits skipped)
  sessions           sessions-sync.py --json
  evals              evals.py --json           (recall@k, traps, permission leaks)
  lint               lint.py --json            (review due, drift, orphans, missing IDs)
and the runner-wide files audit.json (audit.py run --json) and scan.json (decision-scan.py run --json).
Signals that need a person are listed first ("Act on these"); the tables follow.

  health.py --in results/ --out BRAIN-HEALTH.md [--previous BRAIN-HEALTH.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from brainlib import utc_iso  # noqa: E402

KINDS = ("sync", "reconcile", "sessions", "evals", "lint")


def load(folder: Path) -> tuple[dict, dict, dict]:
    per: dict[str, dict] = {}
    for p in sorted(folder.glob("*.json")):
        parts = p.stem.rsplit(".", 1)
        if len(parts) == 2 and parts[1] in KINDS:
            try:
                per.setdefault(parts[0], {})[parts[1]] = json.loads(p.read_text())
            except json.JSONDecodeError as e:
                per.setdefault(parts[0], {})[parts[1]] = {"error": f"unreadable result: {e}"}
    audit = json.loads((folder / "audit.json").read_text()) if (folder / "audit.json").exists() else {}
    scan = json.loads((folder / "scan.json").read_text()) if (folder / "scan.json").exists() else {}
    return per, audit, scan


def signals(per: dict, audit: dict, scan: dict, previous: dict) -> list[str]:
    act = []
    for brain, r in per.items():
        for k in ("sync", "reconcile", "sessions"):
            if r.get(k, {}).get("error") or r.get(k, {}).get("stopped"):
                act.append(f"**{brain}**: {k} failed: {r[k].get('error') or r[k].get('stopped')}")
        drift = r.get("reconcile", {}).get("drift")
        if drift:
            before = (previous.get("drift") or {}).get(brain)
            two = " (second day in a row)" if before else ""
            act.append(f"**{brain}**: drift {drift}{two}")
        ev = r.get("evals", {})
        if ev.get("permission_leaks"):
            act.append(f"**{brain}**: {ev['permission_leaks']} permission leak(s) in golden questions")
        prev_rec = (previous.get("recall") or {}).get(brain)
        if ev.get("recall_at_k") is not None and prev_rec is not None and prev_rec - ev["recall_at_k"] > 5:
            act.append(f"**{brain}**: recall@k fell {prev_rec} → {ev['recall_at_k']}")
        ln = r.get("lint", {})
        if ln.get("missing"):
            act.append(f"**{brain}**: {len(ln['missing'])} decision ID(s) cited in code but missing")
        if r.get("sync", {}).get("held_skipped"):
            act.append(f"**{brain}**: held commits kept out of Cognee (clear or revert them)")
    for f in audit.get("flags", []):
        if f.get("severity") in ("error", "hold", "high"):
            act.append(f"audit: **{f['repo']}** `{f['sha'][:7]}` {f['kind']}: {f['detail']}")
    for e in scan.get("errors", []):
        act.append(f"decision scan: {e}")
    for inv in scan.get("invalid", []):
        act.append(f"decision scan: invalid card in {inv.get('repo')}: {inv.get('path') or inv.get('standup')}")
    return act


def render(per: dict, audit: dict, scan: dict, previous: dict) -> tuple[str, dict]:
    act = signals(per, audit, scan, previous)
    L = ["# BRAIN-HEALTH", "", f"Generated {utc_iso()} by the runner. Bot-owned (`bot/health` branch); do not edit.", ""]
    L += ["## Act on these", ""] + ([f"- {a}" for a in act] or ["- Nothing. All green."]) + [""]
    L += ["## Brains", "", "| Brain | Last sync | Drift | Items | recall@k | Traps | Leaks | Review due | Source drift |",
          "|---|---|---|---|---|---|---|---|---|"]
    state = {"drift": {}, "recall": {}}
    for brain in sorted(per):
        r = per[brain]
        sy, rc, ev, ln = r.get("sync", {}), r.get("reconcile", {}), r.get("evals", {}), r.get("lint", {})
        last = "FAILED" if sy.get("error") else (sy.get("finished") or sy.get("started") or "–")[:16]
        drift = rc.get("drift", "–")
        state["drift"][brain] = rc.get("drift") or 0
        if ev.get("recall_at_k") is not None:
            state["recall"][brain] = ev["recall_at_k"]
        L.append(f"| {brain} | {last} | {drift} | {rc.get('desired_items', sy.get('desired_items', '–'))} | "
                 f"{ev.get('recall_at_k', '–')} | {ev.get('trap_pass_rate', '–')} | {ev.get('permission_leaks', '–')} | "
                 f"{len(ln.get('due', [])) if ln else '–'} | {len(ln.get('drift', [])) if ln else '–'} |")
    L += ["", "## Audit", ""]
    if audit:
        L.append(f"- mode {audit.get('mode')}; flags {len(audit.get('flags', []))}; held commits {len(audit.get('held', []))}")
        warns = [f for f in audit.get("flags", []) if f.get("severity") not in ("error", "hold", "high")]
        for f in warns[:20]:
            L.append(f"  - {f['repo']} `{f['sha'][:7]}` {f['kind']}: {f['detail']}")
    else:
        L.append("- no audit result")
    L += ["", "## Decisions", ""]
    if scan:
        L.append(f"- pending cards {scan.get('pending', 0)}; confirm PRs {len(scan.get('prs', []))}; "
                 f"moved to open questions {len(scan.get('open_moves', []))}")
    else:
        L.append("- no scan result")
    return "\n".join(L) + "\n", state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous", help="the state JSON from the last run (drift and recall trends)")
    a = ap.parse_args(argv)
    per, audit, scan = load(Path(a.inp))
    prev = json.loads(Path(a.previous).read_text()) if a.previous and Path(a.previous).exists() else {}
    md, state = render(per, audit, scan, prev)
    Path(a.out).write_text(md)
    Path(a.out).with_suffix(".json").write_text(json.dumps(state, indent=2))
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
