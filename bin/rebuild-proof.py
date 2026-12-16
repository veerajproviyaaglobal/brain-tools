#!/usr/bin/env python3
"""rebuild-proof.py: prove a fresh rebuild changed nothing in meaning (plan 16.0 step 4).

Two checks, no LLM:
  1. ID coverage: every ID in the old brain (rule IDs, decision refs, OD-n, F- refs, extra patterns) appears in the
     new brain or in restricted-brain. Target: 0 missing.
  2. Text coverage: every substantive line of the old brain's knowledge files appears (normalised) in the new
     brain or restricted-brain. Lines that do not are listed for a person to check: each must be a reworded
     line, a moved stale table (plan S1) or a deliberate drop recorded in schema/migration-map.yaml.

Usage:
  rebuild-proof.py --old OLD_DIR --new NEW_DIR [--restricted DIR] [--ids REGEX ...] [--skip GLOB ...] [--json OUT]
Exit 1 if any ID is missing. Text coverage is reported, and fails below --min-text (default 0.97).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

DEFAULT_IDS = [
    r"\b(?:CO|ORD|CAN|REF|DEL|CMP|PAR|RID|SUP|CAT|COM|MON|TAX|APR|OFF)-\d+\b",
    r"(?<![\w-])OD-\d+\b",
    r"(?<![\w-])(?:Q|L|X|R|C)\d+\b",
    r"\bF-[A-Z]+\d*[a-z]?\b",
    r"\bD-[A-Z]{2,5}-\d{3,}\b",
]


def norm(line: str) -> str:
    s = re.sub(r"<[^>]+>", " ", line)
    s = re.sub(r"[`*_>#|\[\]()]", " ", s)
    s = re.sub(r"^\s*([-+]|\d+\.)\s+", " ", s)
    s = s.replace("’", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def corpus(dirs: list[Path], exclude: list[str] = ()) -> tuple[str, str]:
    raw, normed = [], []
    for d in dirs:
        for p in sorted(d.rglob("*.md")):
            if ".git" in p.parts or any(fnmatch.fnmatch(p.relative_to(d).as_posix(), g) for g in exclude):
                continue
            t = p.read_text(encoding="utf-8", errors="replace")
            raw.append(t)
            normed.extend(norm(x) for x in t.splitlines())
    return "\n".join(raw), "\n".join(normed)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--restricted")
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--skip", nargs="*", default=[])
    ap.add_argument("--exclude", nargs="*", default=["raw/archive/**"],
                    help="new-side paths that do not count as coverage (an archive copy of the old brain would score 100%%)")
    ap.add_argument("--min-chars", type=int, default=30)
    ap.add_argument("--min-text", type=float, default=0.97)
    ap.add_argument("--json")
    a = ap.parse_args()
    old, new = Path(a.old), Path(a.new)
    targets = [new] + ([Path(a.restricted)] if a.restricted else [])
    new_raw, new_norm = corpus(targets, a.exclude)
    id_res = [re.compile(x) for x in (a.ids or DEFAULT_IDS)]
    missing_ids: dict[str, list[str]] = {}
    old_ids: set[str] = set()
    missing_lines: dict[str, list[str]] = {}
    total = found = 0
    for p in sorted(old.rglob("*.md")):
        rel = p.relative_to(old).as_posix()
        if ".git" in p.parts or any(fnmatch.fnmatch(rel, g) for g in a.skip):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for rx in id_res:
            for mid in set(rx.findall(text)):
                old_ids.add(mid)
                if not re.search(r"(?<![\w-])" + re.escape(mid) + r"(?![\w])", new_raw):
                    missing_ids.setdefault(mid, []).append(rel)
        in_code = False
        for line in text.splitlines():
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code or line.lstrip().startswith("#") or set(line.strip()) <= set("|-: "):
                continue
            n = norm(line)
            if len(n) < a.min_chars:
                continue
            total += 1
            if n in new_norm:
                found += 1
            else:
                missing_lines.setdefault(rel, []).append(line.strip()[:200])
    ratio = found / total if total else 1.0
    print(f"IDs in old brain: {len(old_ids)}; missing in new: {len(missing_ids)}")
    for mid, files in sorted(missing_ids.items()):
        print(f"  MISSING {mid}  (in {', '.join(sorted(set(files))[:3])})")
    print(f"Text lines checked: {total}; found verbatim (normalised): {found} ({ratio:.1%})")
    for rel, lines in missing_lines.items():
        print(f"  {rel}: {len(lines)} line(s) not found verbatim")
    if a.json:
        Path(a.json).write_text(json.dumps({"ids_total": len(old_ids), "ids_missing": missing_ids, "text_total": total,
                                            "text_found": found, "text_ratio": ratio, "lines_missing": missing_lines},
                                           indent=1, ensure_ascii=False))
    ok = not missing_ids and ratio >= a.min_text
    print("PROOF OK" if ok else "PROOF FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
