#!/usr/bin/env python3
"""brain-upgrade: bring a brain to the template version of this brain-tools (plan 4.6).

  brain-upgrade.py --root BRAIN [--dry-run] [--to 1.2]
Runs migrations/v<major>_<minor>.py newer than the brain's manifest `template_version`, sets it, runs check.py.
Never commits: the weekly runner job (or a person) commits on a `bot/upgrade-v<x>` branch and opens the PR.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS / "lib"))


def ver(s: str) -> tuple[int, int]:
    m = re.match(r"v?(\d+)[._](\d+)", str(s))
    if not m:
        raise SystemExit(f"bad version {s!r}")
    return int(m.group(1)), int(m.group(2))


def migrations(mig_dir: Path) -> list[tuple[tuple[int, int], Path]]:
    return sorted((ver(p.stem), p) for p in mig_dir.glob("v*_*.py"))


def main(argv=None, mig_dir: Path = TOOLS / "migrations") -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--to", default=(TOOLS / "VERSION").read_text().strip())
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    man = root / "schema/brain.manifest.yaml"
    text = man.read_text()
    m = re.search(r"^template_version:\s*([\d.]+)", text, re.M)
    have = ver(m.group(1)) if m else (1, 0)
    want = ver(a.to)
    todo = [(v, p) for v, p in migrations(mig_dir) if have < v <= want]
    if have >= want:
        print(f"up to date (template {have[0]}.{have[1]})")
        return 0
    for v, p in todo:
        print(f"migration v{v[0]}.{v[1]}:")
        if a.dry_run:
            continue
        spec = importlib.util.spec_from_file_location(p.stem, p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for line in mod.apply(root) or []:
            print(f"  {line}")
    if a.dry_run:
        print(f"dry run: would move {have[0]}.{have[1]} -> {want[0]}.{want[1]}")
        return 0
    new = f"template_version: {want[0]}.{want[1]}"
    text = re.sub(r"^template_version:.*$", new, text, flags=re.M) if m else text.rstrip() + f"\n{new}\n"
    man.write_text(text)
    r = subprocess.run([sys.executable, str(TOOLS / "bin/check.py"), "--root", str(root)], capture_output=True, text=True)
    print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
