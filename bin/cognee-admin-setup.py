#!/usr/bin/env python3
"""cognee-admin-setup.py: the admin-only Cognee steps, run BY AN ADMIN with the lead's yes (D-ORG-004, plan 10.3).

Plan by default: prints every step and changes nothing. With --apply it:
  1. creates the datasets (idempotent: Cognee returns an existing dataset of the same name)
  2. uploads the ontology (schema/proviyaa.ttl, key proviyaa-v1) if it is not there yet
  3. creates one scoped agent key per bot (brain-sync-<brain>, sessions-writer, restricted-sync, cloud-readonly)
     and hands each key straight to `gh secret set` on the runner repo through stdin; the key is never printed
     (cloud-readonly is written to a 0600 file for the admin to paste into the Claude cloud environment)
  4. grants each bot only what access-matrix.yaml lists (write -> read+write+delete; view -> read)
  5. writes the dataset UUIDs into org-brain/datasets.json (commit it by PR)

People's daily keys are made by each person in the web UI (view-only); this script never makes or holds them.

  cognee-admin-setup.py --org-brain DIR --runner OWNER/brain-runner [--apply] [--key-env COGNEE_ADMIN_API_KEY]
The admin key is read from --key-env, or asked for with a hidden prompt. It is never stored or printed.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS / "lib"))
from brainlib import load_yaml  # noqa: E402
from cognee import Cognee  # noqa: E402

PROJECTS = ("onelocal", "contechos", "pramana")
ONTOLOGY_KEY = "proviyaa-v1"
BOTS = [f"brain-sync-{p}" for p in ("org",) + PROJECTS] + ["sessions-writer", "restricted-sync", "cloud-readonly"]
RIGHTS = {"write": ("read", "write", "delete"), "view": ("read",)}


def dataset_names() -> list[str]:
    return ["proviyaa-org", "proviyaa-restricted"] + [f"{p}-{k}" for p in PROJECTS for k in ("brain", "sessions")]


def secret_name(bot: str) -> str:
    return "COGNEE_KEY_" + re.sub(r"[^A-Z0-9]", "_", bot.upper())


def grants(matrix: dict) -> list[tuple[str, str, str]]:
    """(bot, dataset name, right) for every bot identity in access-matrix.yaml cognee: section."""
    out = []
    for ds, rule in (matrix.get("cognee") or {}).items():
        for kind, who in (rule or {}).items():
            for ident in who or []:
                if ident in BOTS:
                    out += [(ident, ds, r) for r in RIGHTS.get(kind, ())]
    return out


def plan_text(matrix: dict, runner: str) -> str:
    L = ["Cognee admin plan (nothing changes without --apply):", "", "1. datasets:"]
    L += [f"   - {n}" for n in dataset_names()]
    L += ["", f"2. ontology {ONTOLOGY_KEY} from brain-tools/schema/proviyaa.ttl", "", "3. agent keys -> secrets:"]
    for b in BOTS:
        dest = "0600 file for the Claude cloud environment" if b == "cloud-readonly" else f"{runner} secret {secret_name(b)}"
        L.append(f"   - {b} -> {dest}")
    L += ["", "4. grants:"]
    L += [f"   - {b}: {r} on {ds}" for b, ds, r in grants(matrix)]
    L += ["", "5. org-brain/datasets.json gets the UUIDs (commit by PR)"]
    return "\n".join(L)


def multipart(fields: dict[str, str], file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    b = "----admin" + uuid.uuid4().hex
    parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                 "Content-Type: text/turtle\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def put_secret(runner: str, name: str, value: str, gh: str = "gh") -> None:
    r = subprocess.run([gh, "secret", "set", name, "--repo", runner], input=value, text=True, capture_output=True)
    if r.returncode:
        raise SystemExit(f"gh secret set {name} failed: {r.stderr.strip()[:200]}")


def apply(c: Cognee, org: Path, runner: str, matrix: dict, keys_dir: Path, gh: str = "gh") -> dict:
    ids = {}
    for n in dataset_names():
        ids[n] = c._call("POST", "/api/v1/datasets/", {"name": n})["id"]
        print(f"dataset {n}: {ids[n]}")
    have = c._call("GET", "/api/v1/ontologies") or {}
    if ONTOLOGY_KEY not in json.dumps(have):
        body, ctype = multipart({"ontology_key": ONTOLOGY_KEY, "description": "Proviyaa brain ontology v1"},
                                "ontology_file", "proviyaa.ttl", (TOOLS / "schema/proviyaa.ttl").read_bytes())
        status, raw = c._send("POST", "/api/v1/ontologies", body, ctype)
        if status >= 300:
            raise SystemExit(f"ontology upload -> HTTP {status}: {raw[:200].decode(errors='replace')}")
        print(f"ontology {ONTOLOGY_KEY}: uploaded")
    else:
        print(f"ontology {ONTOLOGY_KEY}: already there")
    existing = json.dumps(c._call("GET", "/api/v1/agents/list") or [])
    agent_ids = {}
    for b in BOTS:
        if f'"{b}"' in existing:
            print(f"agent {b}: exists (its key cannot be shown again; rotate it in the web UI if lost)")
            continue
        a = c._call("POST", f"/api/v1/agents/create?name={b}")
        agent_ids[b] = a["agentId"]
        if b == "cloud-readonly":
            keys_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            f = keys_dir / "cloud-readonly.key"
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(a["agentApiKey"])
            print(f"agent {b}: key written to {f} (0600). Paste it into the Claude cloud environment, then delete the file.")
        else:
            put_secret(runner, secret_name(b), a["agentApiKey"], gh)
            print(f"agent {b}: key stored as {runner} secret {secret_name(b)}")
    for b, ds, r in grants(matrix):
        if b in agent_ids:
            c._call("POST", f"/api/v1/permissions/datasets/{agent_ids[b]}?permission_name={r}", [ids[ds]])
            print(f"grant {b}: {r} on {ds}")
    reg_path = org / "datasets.json"
    reg = json.loads(reg_path.read_text())
    reg["org"], reg["restricted"] = ids["proviyaa-org"], ids["proviyaa-restricted"]
    for p in PROJECTS:
        reg["projects"].setdefault(p, {"active": "brain"}).update({"brain": ids[f"{p}-brain"], "sessions": ids[f"{p}-sessions"]})
    reg_path.write_text(json.dumps(reg, indent=2) + "\n")
    print(f"{reg_path}: UUIDs written. Commit it by PR, then re-run brain-setup on every machine.")
    return ids


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--org-brain", required=True)
    ap.add_argument("--runner", required=True, help="OWNER/brain-runner")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--key-env", default="COGNEE_API_KEY", help="env name of the admin key; also read from ~/.cognee/.env")
    ap.add_argument("--keys-dir", default=str(Path.home() / ".proviyaa-brain/keys"))
    a = ap.parse_args(argv)
    org = Path(a.org_brain)
    matrix = load_yaml(org / "access-matrix.yaml") or {}
    print(plan_text(matrix, a.runner))
    if not a.apply:
        print("\nPlan only. Run again with --apply, signed in as an admin, after the lead's yes.")
        return 0
    from cognee import _dotenv
    if not os.environ.get(a.key_env) and _dotenv().get(a.key_env):
        print(f"Using {a.key_env} from ~/.cognee/.env (not shown).")
    elif not os.environ.get(a.key_env):
        if not sys.stdin.isatty():
            raise SystemExit(f"{a.key_env} is not set and there is no terminal to ask for it")
        os.environ[a.key_env] = getpass.getpass("Cognee ADMIN key (hidden, not stored): ")
    c = Cognee(key_env=a.key_env)
    apply(c, org, a.runner, matrix, Path(a.keys_dir))
    os.environ.pop(a.key_env, None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
