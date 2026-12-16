#!/usr/bin/env python3
"""brain-query: one command for the routing table (plan 12.1-12.3). Context only, no second LLM call.

  brain-query <type> "<question>" [--top-k N] [--tag lane:ops ...] [--dataset brain|sessions|org|<uuid>] [--project P]

Types (cheapest first):  lexical (CHUNKS_LEXICAL) · chunks (CHUNKS) · summaries (SUMMARIES) · graph (GRAPH_COMPLETION,
only_context) · temporal (TEMPORAL) · broad (BROAD, on request) · code (CODE).
Dataset UUIDs come from org-brain datasets.json (never typed by hand). The restricted dataset is never chosen here.
Before calling this: read index.md and rg the brain folder (they are free and exact).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import load_manifest  # noqa: E402

TYPES = {"lexical": ("CHUNKS_LEXICAL", 5), "chunks": ("CHUNKS", 5), "summaries": ("SUMMARIES", 5),
         "graph": ("GRAPH_COMPLETION", 10), "temporal": ("TEMPORAL", 10), "broad": ("BROAD", 10),
         "code": ("CODE", 10), "area": ("GRAPH_SUMMARY_COMPLETION", 10)}


def registry_path() -> Path:
    env = os.environ.get("BRAIN_DATASETS_JSON")
    if env:
        return Path(env)
    here = Path(__file__).resolve().parent.parent.parent
    return here / "org-brain" / "datasets.json"


def resolve(dataset: str, project: str | None, reg: dict) -> list[str]:
    if len(dataset) == 36 and dataset.count("-") == 4:
        return [dataset]
    if dataset == "org":
        key = "proviyaa-org"
    else:
        if not project:
            raise SystemExit("--project is needed outside a brain folder")
        key = f"{project}-{dataset}"
    entry = reg.get("datasets", {}).get(key) or {}
    if entry.get("restricted"):
        raise SystemExit("the restricted dataset is read only from a lead's dedicated folder, never by brain-query")
    uid = entry.get(entry.get("active", "id")) if entry.get("active") else entry.get("id")
    if not uid:
        raise SystemExit(f"{key} has no UUID in datasets.json yet (created by an admin in the web UI, plan K9)")
    return [uid]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("type", choices=sorted(TYPES))
    ap.add_argument("question")
    ap.add_argument("--top-k", type=int)
    ap.add_argument("--tag", action="append", default=[])
    ap.add_argument("--dataset", default="brain")
    ap.add_argument("--project")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--key-env", default="COGNEE_API_KEY")
    a = ap.parse_args(argv)
    project = a.project
    if not project:
        try:
            project = load_manifest(Path.cwd()).project
        except SystemExit:
            project = None
    reg = json.loads(registry_path().read_text()) if registry_path().exists() else {}
    ids = resolve(a.dataset, project, reg)
    st, k = TYPES[a.type]
    from cognee import Cognee, CogneeError
    try:
        res = Cognee(key_env=a.key_env).search(a.question, ids, st, a.top_k or k, a.tag or None,
                                                only_context=True)
    except CogneeError as e:
        print(f"memory unavailable ({str(e)[:120]}): answer from the files (index.md, rg) and say so")
        return 2
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
    else:
        for r in res:
            text = r.get("search_result") if isinstance(r, dict) else r
            print(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
