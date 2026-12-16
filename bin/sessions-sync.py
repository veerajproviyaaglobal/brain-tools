#!/usr/bin/env python3
"""sessions-sync.py: the decision scan's JSON -> each project's `-sessions` Cognee dataset (plan 7.6, 14.5).

Pending cards and standups from `decision-scan.py run --json` become items; closed cards are forgotten; the
retention sweep (D-ORG-006) forgets standups after 60 days and lessons after 90 days. Only items this tool owns
(names starting card- / standup- / lesson-) are ever touched, and never in a restricted dataset.

  sessions-sync.py --scan scan.json --datasets org-brain/datasets.json [--dry-run] [--json out.json]
Key: COGNEE_API_KEY (the `sessions-writer` key in brain-runner; never printed).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from brainlib import IST, md5  # noqa: E402

OWNED = ("card-", "standup-", "lesson-")
KEEP_DAYS = {"standup-": 60, "lesson-": 90}
MAX_FORGET = 50


class SyncError(Exception):
    pass


def slug_to_uuid(reg: dict) -> dict[str, str]:
    out = {}
    for project, d in (reg.get("projects") or {}).items():
        if d.get("sessions"):
            out[f"{project}-sessions"] = d["sessions"]
    return out


def item_date(name: str) -> dt.date | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    try:
        return dt.date.fromisoformat(m.group(1)) if m else None
    except ValueError:
        return None


def plan(scan: dict, live: dict[str, list[dict]], today: dt.date) -> dict[str, dict]:
    """Per dataset slug: items to add and data ids to forget. Pure, so tests can check every choice."""
    want: dict[str, dict[str, str]] = {}
    for it in scan.get("sessions", []):
        want.setdefault(it["dataset"], {})[it["name"]] = it["text"]
    explicit = {}
    for f in scan.get("forget", []):
        explicit.setdefault(f["dataset"], set()).add(f["name"])
    out = {}
    for ds in sorted(set(want) | set(explicit) | set(live)):
        if "restricted" in ds:
            raise SyncError(f"{ds}: restricted content never goes to a sessions dataset")
        items = [x for x in live.get(ds, []) if str(x.get("name", "")).startswith(OWNED)]
        desired = want.get(ds, {})
        add, forget = [], []
        by_name: dict[str, list[dict]] = {}
        for x in items:
            by_name.setdefault(x["name"], []).append(x)
        for name, text in desired.items():
            have = by_name.get(name, [])
            h = md5(text)
            if not any(x.get("contentHash") == h for x in have):
                add.append((name, text))
            forget += [x["id"] for x in have if x.get("contentHash") != h]
            forget += [x["id"] for x in have if x.get("contentHash") == h][1:]  # duplicates
        for name, have in by_name.items():
            if name in desired:
                continue
            why = None
            if name in explicit.get(ds, set()):
                why = "closed"
            elif name.startswith("card-") and scan.get("sessions") is not None:
                why = "no longer pending"  # the scan lists every pending card each night
            else:
                for prefix, days in KEEP_DAYS.items():
                    d = item_date(name)
                    if name.startswith(prefix) and d and (today - d).days > days:
                        why = f"older than {days} days"
            if why:
                forget += [x["id"] for x in have]
        out[ds] = {"add": add, "forget": forget}
    return out


def run(a, client) -> dict:
    scan = json.loads(Path(a.scan).read_text())
    reg = json.loads(Path(a.datasets).read_text())
    uuids = slug_to_uuid(reg)
    slugs = {it["dataset"] for it in scan.get("sessions", [])} | {f["dataset"] for f in scan.get("forget", [])}
    slugs |= set(uuids) if a.sweep_all else set()
    # The org brain has no sessions dataset by design (only projects do): its pending cards wait in the
    # confirm PR alone. Skip them with a note; a missing PROJECT sessions dataset is still an error.
    no_sessions_by_design = sorted(s for s in slugs if s in ("global-sessions", "org-sessions"))
    if no_sessions_by_design:
        print(f"sessions-sync: skipped {', '.join(no_sessions_by_design)} (the org brain has no sessions dataset)")
        slugs -= set(no_sessions_by_design)
        scan = {**scan, "sessions": [i for i in scan.get("sessions", []) if i["dataset"] in slugs],
                "forget": [f for f in scan.get("forget", []) if f["dataset"] in slugs]}
    missing = [s for s in slugs if not uuids.get(s) or uuids[s].startswith("TODO")]
    if missing:
        raise SyncError("no dataset UUID in datasets.json for: " + ", ".join(sorted(missing)))
    live = {s: client.data(uuids[s]) for s in slugs}
    today = (dt.datetime.now(dt.timezone.utc) if not a.today else dt.datetime.fromisoformat(a.today)).astimezone(IST).date()
    p = plan(scan, live, today)
    total_forget = sum(len(v["forget"]) for v in p.values())
    if total_forget > MAX_FORGET and not a.allow_big:
        raise SyncError(f"safety cap: {total_forget} forgets (max {MAX_FORGET}); check, then rerun with --allow-big")
    summary = {"datasets": {s: {"add": len(v["add"]), "forget": len(v["forget"])} for s, v in p.items()},
               "dry_run": bool(a.dry_run)}
    if a.dry_run:
        return summary
    for s, v in p.items():
        ds = uuids[s]
        if v["add"]:
            for i in range(0, len(v["add"]), 20):
                batch = v["add"][i:i + 20]
                client.add(ds, [(n + ".md", t) for n, t in batch], ["tier:T2", "status:proposed"])
            client.cognify(ds)
            client.wait(ds)
        for data_id in v["forget"]:  # add, then forget
            client.forget_item(ds, data_id)
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scan", required=True)
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-big", action="store_true")
    ap.add_argument("--sweep-all", action="store_true", help="also run the retention sweep on datasets with no news")
    ap.add_argument("--today", help="ISO time, for tests")
    ap.add_argument("--key-env", default="COGNEE_API_KEY")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    try:
        s = run(a, _client(a))
    except SyncError as e:
        print(f"sessions-sync FAILED: {e}")
        return 1
    if a.json:
        Path(a.json).write_text(json.dumps(s, indent=2))
    for ds, v in s["datasets"].items():
        print(f"{ds}: add {v['add']}, forget {v['forget']}" + (" (dry run)" if s["dry_run"] else ""))
    print("OK")
    return 0


def _client(a):
    from cognee import Cognee
    return Cognee(key_env=a.key_env)


if __name__ == "__main__":
    sys.exit(main())
