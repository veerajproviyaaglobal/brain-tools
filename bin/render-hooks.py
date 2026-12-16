#!/usr/bin/env python3
"""render-hooks.py: print what schema/hooks.yaml and schema/never-do.yaml become for each tool (plan 8.1 step 6, 14.3).

  render-hooks.py claude [--hard-off]      Claude Code: {"hooks": …, "permissions": {"deny": …, "ask": …}}
                                           (the block brain-setup merges into .claude/settings.local.json)
  render-hooks.py codex                    Codex: the ~/.codex/hooks.json shape {"hooks": …}
  render-hooks.py codex-rules              Codex: ~/.codex/rules/proviyaa-brain.rules (prefix rules)
  render-hooks.py gaps                     what Codex prefix rules cannot express, per never-do rule

Read-only: prints, never writes. brain-setup does the writing (with backups).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from setuplib import claude_permissions, codex_rules_text, load_never_do, render_hooks  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["claude", "codex", "codex-rules", "gaps"])
    ap.add_argument("--hard-off", action="store_true", help="Claude: render for a One Local (capture hard-off) folder")
    a = ap.parse_args(argv)
    if a.what == "claude":
        print(json.dumps({"hooks": render_hooks("claude", a.hard_off), "permissions": claude_permissions(a.hard_off)}, indent=2))
    elif a.what == "codex":
        print(json.dumps({"hooks": render_hooks("codex")}, indent=2))
    elif a.what == "codex-rules":
        print(codex_rules_text(), end="")
    else:
        for r in load_never_do():
            print(f"{r['id']} (row {r['row']}, scope {r['scope']}): {' '.join(str(r.get('codex_gap', 'none')).split())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
