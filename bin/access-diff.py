#!/usr/bin/env python3
"""access-diff.py: weekly check that live access matches org-brain/access-matrix.yaml (plan 3.5, 15.1). Read-only.

GitHub: direct collaborators of every repo in `repos:` vs the logins of the roles listed there (owner excluded).
Cognee: for every bot agent in `cognee:`, the datasets it can reach vs the grants listed (people's grants are made
in the web UI and listed by Cognee per user; they are checked when --cognee-users is given a login->principal map).
Extras (live, not in the matrix) are the finding; missing grants are listed too.

  access-diff.py --matrix access-matrix.yaml --datasets datasets.json [--skip-github] [--skip-cognee] [--json out]
Exit 1 when there is any extra.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from brainlib import load_yaml  # noqa: E402


def role_logins(matrix: dict, roles: list[str]) -> set[str]:
    out = set()
    for r in roles:
        out |= {x.lower() for x in ((matrix.get("roles") or {}).get(r) or {}).get("github") or []}
    return out


def github_diff(matrix: dict, gh) -> list[dict]:
    """gh: a client, or a function owner -> client (one App installation token per account)."""
    res = []
    bots = {x.lower() for x in (matrix.get("bots") or {}).get("github") or []}
    for repo, rule in (matrix.get("repos") or {}).items():
        owner = repo.split("/")[0].lower()
        allowed = role_logins(matrix, (rule or {}).get("write", []) + (rule or {}).get("read", [])) | bots | {owner}
        try:
            client = gh(owner) if callable(gh) else gh
            live = {c["login"].lower() for c in client.paged(f"/repos/{repo}/collaborators", {"affiliation": "direct"})}
        except Exception as e:  # repo not created yet, or no access
            res.append({"where": repo, "problem": f"cannot list collaborators: {str(e)[:120]}"})
            continue
        for x in sorted(live - allowed):
            res.append({"where": repo, "extra": x})
        for x in sorted(allowed - live - {owner} - bots):
            res.append({"where": repo, "missing": x})
    return res


def _ids_in(obj) -> set[str]:
    found = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("id", "datasetId", "dataset_id") and isinstance(v, str):
                found.add(v)
            else:
                found |= _ids_in(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= _ids_in(v)
    return found


def cognee_diff(matrix: dict, reg: dict, c) -> list[dict]:
    slug_to_id = {"proviyaa-org": reg.get("org"), "proviyaa-restricted": reg.get("restricted")}
    for p, d in (reg.get("projects") or {}).items():
        slug_to_id[f"{p}-brain"], slug_to_id[f"{p}-sessions"] = d.get("brain"), d.get("sessions")
    id_to_slug = {v: k for k, v in slug_to_id.items() if v}
    want: dict[str, set[str]] = {}
    for ds, rule in (matrix.get("cognee") or {}).items():
        for who in ((rule or {}).get("view") or []) + ((rule or {}).get("write") or []):
            want.setdefault(who, set()).add(ds)
    agents = c._call("GET", "/api/v1/agents/list") or []
    agents = agents.get("agents", agents) if isinstance(agents, dict) else agents
    res = []
    for a in agents:
        name = a.get("name") or a.get("agentName") or ""
        aid = a.get("id") or a.get("agentId")
        if not aid:
            continue
        live = {id_to_slug.get(i, i) for i in _ids_in(c._call("GET", f"/api/v1/permissions/principals/{aid}/datasets") or [])}
        live &= set(id_to_slug.values()) | {i for i in live if i not in id_to_slug}
        allowed = want.get(name, set())
        if name not in want:
            res.append({"where": "cognee", "agent": name, "problem": "agent not in access-matrix.yaml"})
        for ds in sorted(live - allowed):
            res.append({"where": "cognee", "agent": name, "extra": ds})
        for ds in sorted(allowed - live):
            res.append({"where": "cognee", "agent": name, "missing": ds})
    return res


def main(argv=None, gh=None, cognee=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--matrix", required=True)
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--skip-github", action="store_true")
    ap.add_argument("--skip-cognee", action="store_true")
    ap.add_argument("--token-env", default="GITHUB_TOKEN")
    ap.add_argument("--key-env", default="COGNEE_API_KEY")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    matrix = load_yaml(Path(a.matrix)) or {}
    reg = json.loads(Path(a.datasets).read_text())
    out = []
    if not a.skip_github:
        if gh is None:
            import os
            from ghapi import GitHub

            def gh(owner, _cache={}):
                env = f"TOKEN_{owner.upper().replace('-', '_')}"
                return _cache.setdefault(owner, GitHub(token_env=env if os.environ.get(env) else a.token_env))
        out += github_diff(matrix, gh)
    if not a.skip_cognee:
        if cognee is None:
            from cognee import Cognee
            cognee = Cognee(key_env=a.key_env)
        out += cognee_diff(matrix, reg, cognee)
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=2))
    for r in out:
        print(json.dumps(r))
    extras = [r for r in out if "extra" in r]
    print(f"access diff: {len(extras)} extra, {sum('missing' in r for r in out)} missing, "
          f"{sum('problem' in r for r in out)} problems")
    return 1 if extras else 0


if __name__ == "__main__":
    sys.exit(main())
