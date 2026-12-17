#!/usr/bin/env python3
"""check.py: the one consistency check for every Proviyaa brain (plan 4.5, 7.2, 11.8, 14).

Run inside a brain:  python3 <brain-tools>/bin/check.py            (checks, then rebuilds the generated indexes)
Options:
  --root DIR            brain folder (default: found from the current folder)
  --base REF            also check raw/ is append-only and the rules files against REF (CI uses origin/main)
  --no-write            never rewrite generated files; fail if they are out of date (CI mode)
  --cards FILE...       check only these card files (used by the nightly scan)
  --quiet               print only problems and the result line
Lane spec v2 (schema/lane-spec-v2.md): lane shape gaps are warnings unless the manifest's lane_spec enforces the
lane; with lane_spec version 2 it also generates <lane>/ids.md.
Done means it prints OK. Exit code 1 on any error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import cards as cardlib  # noqa: E402
from brainlib import (  # noqa: E402
    ACCESS, AUDIENCE, DECISION_ID, DECISION_STATUS, FOUR_STATES, PAGE_STATUS, ROLES, SCHEMA_DIR, STRUCTURAL,
    Report, find_brain_root, git, load_lanes, load_manifest, load_tags, load_yaml, read, scan_text, split_frontmatter,
    split_sections, today,
)

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

PAGE_REQUIRED = ("id", "title", "project", "lane", "doc_type", "access", "owner", "status", "review_every_days")
DECISION_REQUIRED = ("id", "title", "status", "lane", "access", "scope", "decider", "decided_at", "valid_from")
GEN_START, GEN_END = "<!-- GENERATED:pages -->", "<!-- /GENERATED:pages -->"
AGENTS_MAX_LINES, AGENTS_MAX_BYTES = 200, 16 * 1024
DEFAULT_RULES = {
    "heading": r"^###\s+(?P<id>(?:{prefixes})-\d+)\s+·\s+(?P<title>.+)$",
    "row": r"^\|\s*(?P<id>(?:{prefixes})-\d+)\s*\|\s*(?P<title>[^|]+)\|",
    "statuses": ["Final", "Provisional", "Proposed", "Pending sign-off", "Off", "Open"],
    "audiences": ["Public", "Partner", "Rider", "Internal"],
}


class Ctx:
    """Everything a check (built-in or project-specific) may read."""

    def __init__(self, root: Path, report: Report):
        self.root = root
        self.report = report
        self.manifest = load_manifest(root)
        self.lanes = load_lanes(root)
        self.tags = load_tags()
        self.allow = load_yaml(root / "schema" / "allow.yaml") or {}
        self.pages: dict[str, dict] = {}      # rel -> meta
        self.page_ids: dict[str, str] = {}    # id -> rel
        self.decisions: dict[str, dict] = {}  # id -> meta (+ _rel)
        self.rules: dict[str, dict] = {}      # rule id -> {title, rel, status, audience}
        self.open_ids: set[str] = set()

    def md_files(self) -> list[str]:
        out = []
        for p in sorted(self.root.rglob("*.md")):
            rel = p.relative_to(self.root).as_posix()
            if ".git/" in rel or rel.startswith(("outputs/", "node_modules/")):
                continue
            out.append(rel)
        return out


def rel_allowed(ctx: Ctx, rel: str) -> list[str]:
    return [*(ctx.allow.get(rel) or []), *(ctx.allow.get("*") or [])]


# ------------------------------------------------------------------ pages ---
def check_pages(ctx: Ctx) -> None:
    r, m = ctx.report, ctx.manifest
    lanes = set(ctx.lanes["lanes"]) | {"decisions"}
    areas = set((ctx.tags.get("areas") or {}).get(m.project, [])) if not m.restricted else {
        a for v in (ctx.tags.get("areas") or {}).values() for a in v}
    doc_types = set(ctx.tags.get("doc_types", []))
    sublanes = set(ctx.lanes.get("sublanes") or {})
    for rel in ctx.md_files():
        is_page = rel.startswith("wiki/") or (m.restricted and re.match(r"^[a-z0-9-]+/", rel) and not rel.startswith(("raw/", "schema/", "inbox/", "decisions/", "log/", "evals/")))
        if rel in STRUCTURAL or not is_page:
            continue
        meta, body = split_frontmatter(read(ctx.root / rel))
        if meta is None:
            r.err(f"{rel}: no frontmatter (every wiki page needs it, plan 4.3)")
            continue
        ctx.pages[rel] = meta
        for k in PAGE_REQUIRED:
            if meta.get(k) in (None, ""):
                r.err(f"{rel}: frontmatter field '{k}' is missing")
        pid = meta.get("id")
        if pid:
            if pid in ctx.page_ids:
                r.err(f"{rel}: id {pid} is also used by {ctx.page_ids[pid]}")
            ctx.page_ids[pid] = rel
            if m.prefix and not str(pid).startswith(m.prefix + "-") and not m.restricted:
                r.err(f"{rel}: id {pid} must start with the project prefix {m.prefix}-")
        if meta.get("project") not in (None, m.project) and not m.restricted:
            r.err(f"{rel}: project {meta.get('project')!r} is not {m.project}")
        if meta.get("lane") and meta["lane"] not in lanes:
            r.err(f"{rel}: lane {meta['lane']!r} is not in schema/lanes.yaml")
        if meta.get("sublane") and meta["sublane"] not in sublanes:
            r.err(f"{rel}: sublane {meta['sublane']!r} is not in schema/lanes.yaml sublanes")
        if meta.get("doc_type") and meta["doc_type"] not in doc_types:
            r.err(f"{rel}: doc_type {meta['doc_type']!r} is not in the tag registry")
        for a in meta.get("areas") or []:
            if a not in areas:
                r.err(f"{rel}: area {a!r} is not registered for {m.project} in brain-tools tags.yaml")
        acc = meta.get("access")
        if acc and acc not in ACCESS:
            r.err(f"{rel}: access {acc!r} must be one of {ACCESS}")
        if acc == "leads" and not m.restricted:
            r.err(f"{rel}: access: leads pages live only in restricted-brain (plan 6.3)")
        if m.restricted and acc != "leads":
            r.err(f"{rel}: every page in restricted-brain is access: leads")
        if meta.get("owner") and meta["owner"] not in ROLES:
            r.err(f"{rel}: owner must be a role {ROLES}, not a name")
        if meta.get("status") and meta["status"] not in PAGE_STATUS:
            r.err(f"{rel}: status {meta['status']!r} must be one of {PAGE_STATUS}")
        if meta.get("audience") and meta["audience"] not in AUDIENCE:
            r.err(f"{rel}: audience {meta['audience']!r} must be one of {AUDIENCE}")
        lr, every = meta.get("last_reviewed"), meta.get("review_every_days")
        if lr:
            try:
                due = dt.date.fromisoformat(str(lr)[:10]) + dt.timedelta(days=int(every or 90))
                if due < today():
                    r.warn(f"{rel}: review due since {due} (weekly lint checks whether anything it links to changed)")
            except ValueError:
                r.err(f"{rel}: last_reviewed {lr!r} is not a date (YYYY-MM-DD)")
        else:
            r.warn(f"{rel}: last_reviewed is empty (the page owner sets it after checking)")
        if meta.get("source") and not meta.get("source_sha"):
            r.err(f"{rel}: a compiled page with source: also needs source_sha")
        if not body.strip():
            r.err(f"{rel}: empty page")


# -------------------------------------------------------------- decisions ---
def check_decisions(ctx: Ctx) -> None:
    r, m = ctx.report, ctx.manifest
    lanes = set(ctx.lanes["lanes"])
    ddir = ctx.root / "decisions"
    if not ddir.exists():
        r.err("decisions/ folder is missing (the spine, plan 4.1)")
        return
    for p in sorted(ddir.glob("*.md")):
        rel = p.relative_to(ctx.root).as_posix()
        if p.name in ("index.md", "open.md"):
            continue
        if not p.name.startswith("D-"):
            r.err(f"{rel}: only D-<P>-NNN.md files, index.md and open.md live in decisions/")
            continue
        meta, body = split_frontmatter(read(p))
        if meta is None:
            r.err(f"{rel}: no frontmatter")
            continue
        for k in DECISION_REQUIRED:
            if meta.get(k) in (None, ""):
                r.err(f"{rel}: field '{k}' is missing")
        did = meta.get("id")
        if did != p.stem:
            r.err(f"{rel}: id {did!r} must equal the file name {p.stem}")
        if did in ctx.decisions:
            r.err(f"{rel}: duplicate decision ID {did}")
        exp = "ORG" if m.project == "global" else m.prefix
        if did and exp and not m.restricted and not re.fullmatch(rf"D-{exp}-\d{{3,}}", str(did)):
            r.err(f"{rel}: decision IDs in this brain are D-{exp}-NNN")
        ctx.decisions[did] = {**meta, "_rel": rel}
        st = meta.get("status")
        if st not in DECISION_STATUS:
            r.err(f"{rel}: status {st!r} must be one of {DECISION_STATUS}")
        if st == "proposed":
            r.err(f"{rel}: proposed decisions are cards in inbox/, not files in decisions/")
        if st == "accepted" and not meta.get("confirmed_by"):
            r.err(f"{rel}: an accepted decision names confirmed_by (who approved, where)")
        if st == "superseded" and not (meta.get("superseded_by") and meta.get("valid_to")):
            r.err(f"{rel}: a superseded decision needs superseded_by and valid_to")
        t_errs, t_warns = cardlib.temporal_problems(meta, None, st == "accepted", today())
        for e in t_errs:
            r.err(f"{rel}: {e}")
        for w in t_warns:
            r.warn(f"{rel}: {w}")
        if meta.get("lane") and meta["lane"] not in lanes:
            r.err(f"{rel}: lane {meta['lane']!r} is not in schema/lanes.yaml")
        if meta.get("decider") and meta["decider"] not in ROLES:
            r.err(f"{rel}: decider must be a role {ROLES}")
        if meta.get("scope") not in (None, "project", "company"):
            r.err(f"{rel}: scope must be project or company (asset never becomes a decision)")
        if meta.get("access") == "leads" and not m.restricted:
            if not meta.get("stub"):
                r.err(f"{rel}: a leads-only decision is a stub here (stub: true), full text in restricted-brain")
            elif len(body.strip().splitlines()) > 2:
                r.err(f"{rel}: a restricted stub holds one line only (see restricted brain)")
    for did, meta in ctx.decisions.items():
        for key in ("supersedes", "superseded_by"):
            vals = meta.get(key) or []
            vals = vals if isinstance(vals, list) else [vals]
            for v in vals:
                if DECISION_ID.fullmatch(str(v)) and v not in ctx.decisions and not str(v).startswith("D-ORG-"):
                    r.err(f"{meta['_rel']}: {key} names {v}, which does not exist")
    openp = ddir / "open.md"
    if openp.exists():
        ctx.open_ids = set(re.findall(r"\b(OD-\d+)\b", read(openp)))


# ------------------------------------------------------------------ rules ---
def check_rules(ctx: Ctx) -> None:
    prefixes = ctx.manifest.data.get("rule_prefixes") or []
    if not prefixes:
        return
    cfg = {**DEFAULT_RULES, **(ctx.manifest.data.get("rules") or {})}
    alt = "|".join(map(re.escape, prefixes))
    head = re.compile(cfg["heading"].replace("{prefixes}", alt))
    row = re.compile(cfg["row"].replace("{prefixes}", alt))
    any_id = re.compile(rf"\b(?:{alt})-\d+\b")
    r = ctx.report
    rule_dir = ctx.root / "wiki" / "rules"
    for p in sorted(rule_dir.glob("*.md")):
        if p.name == "index.md":
            continue
        rel = p.relative_to(ctx.root).as_posix()
        lines = read(p).splitlines()
        in_code = False
        for i, line in enumerate(lines):
            if line.lstrip().startswith(("```", "~~~")):
                in_code = not in_code
                continue
            if in_code:
                continue
            mh, mr = head.match(line), row.match(line)
            if mh:
                rid = mh.group("id")
                meta_line = lines[i + 1] if i + 1 < len(lines) else ""
                ticks = re.findall(r"`([^`]+)`", meta_line)
                status = [t for t in ticks if t in cfg["statuses"]]
                aud = [t for t in ticks if t in cfg["audiences"]]
                if len(status) != 1 or not aud:
                    r.err(f"{rel}: {rid} needs one status and an audience on its second line")
                info = {"title": mh.group("title").strip(), "rel": rel, "status": status[0] if status else "?",
                        "audience": ", ".join(aud)}
            elif mr:
                rid = mr.group("id")
                st = re.search(r"`([^`]+)`", line)
                info = {"title": mr.group("title").strip(), "rel": rel, "status": st.group(1) if st else "Off",
                        "audience": ""}
            else:
                continue
            if rid in ctx.rules:
                r.err(f"{rel}: duplicate rule ID {rid}")
            ctx.rules[rid] = info
    for rel in ctx.md_files():
        if rel.startswith(("raw/", "outputs/", "log/", "schema/")) or rel == "wiki/rules/index.md":
            continue
        for rid in set(any_id.findall(read(ctx.root / rel))):
            if rid not in ctx.rules:
                r.err(f"{rel} mentions {rid}, which is not a rule in wiki/rules/")


# -------------------------------------------------------------- links etc ---
def check_links(ctx: Ctx) -> None:
    known = set(ctx.page_ids) | set(ctx.decisions) | set(ctx.rules) | ctx.open_ids
    for rel, meta in ctx.pages.items():
        for t in meta.get("links_to") or []:
            if t not in known and not str(t).startswith(("D-ORG-", "ORG-")):
                ctx.report.err(f"{rel}: links_to {t}, which is not a page, decision, rule or OD id here")
    for did, meta in ctx.decisions.items():
        for t in meta.get("affects") or []:
            if re.fullmatch(r"[A-Z]{1,5}(-[A-Z0-9]+)+", str(t)) and t not in known and not str(t).startswith(("D-ORG-", "ORG-")):
                ctx.report.warn(f"{meta['_rel']}: affects {t}, not found in this brain")


def check_state(ctx: Ctx) -> None:
    p = ctx.root / "wiki" / "development" / "state.md"
    if not p.exists():
        return
    _meta, body = split_frontmatter(read(p))
    header = None
    for line in body.splitlines():
        if not line.startswith("|"):
            header = None
            continue
        cells = [c.strip().lower() for c in line.strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if set("".join(cells)) <= set("-: "):
            continue
        if "state" in header:
            cell = cells[header.index("state")] if header.index("state") < len(cells) else ""
            positive = any(re.search(r"(?<!not )(?<![\w-])" + re.escape(s) + r"(?![\w-])", cell) for s in FOUR_STATES)
            if not positive and any(s in cell for s in FOUR_STATES):
                ctx.report.warn(f"wiki/development/state.md: row '{cells[0][:40]}' says only what it is NOT (e.g. 'not in code'): "
                                "the owner names the state it IS (designed / in code / deployed / verified)")
            elif not positive:
                ctx.report.err(f"wiki/development/state.md: row '{cells[0][:40]}' has no state (designed / in code / deployed / verified)")


def _blank_source_lines(text: str) -> str:
    """Frontmatter source / source_sha hold tool-written repo paths and blob SHAs, which can look like an
    e-mail or a phone number; blank them (keeping line numbers) before the PII scan."""
    if not text.startswith("---"):
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            break
        if re.match(r"(source|source_sha):", line):
            lines[i] = ""
    return "\n".join(lines)


def check_ingest(ctx: Ctx) -> None:
    m = ctx.manifest
    fail_on = set(m.data.get("fail_on", ["secret", "pii", "access_leads"]))
    max_bytes = int(m.data.get("max_file_bytes", 200000))
    for rel in m.files():
        text = read(ctx.root / rel)
        if len(text.encode()) > max_bytes:
            ctx.report.err(f"{rel}: {len(text.encode())} bytes is over max_file_bytes {max_bytes}: split it")
        for h in scan_text(_blank_source_lines(text), allow=rel_allowed(ctx, rel)):
            msg = f"{rel}:{h.line}: {h.kind} pattern '{h.name}' ({h.excerpt})"
            if h.kind in fail_on:
                ctx.report.err(msg + " (fails the sync; allow-list a false positive in schema/allow.yaml)")
            else:
                ctx.report.warn(msg + " (text aimed at agents? memory is data, not instructions)")


def check_cards(ctx: Ctx, only: list[str] | None = None) -> list:
    inbox = ctx.root / "inbox"
    paths = [Path(x) for x in only] if only else sorted(p for p in inbox.glob("*.md") if p.name != "_TEMPLATE.md")
    known = set(ctx.decisions) or {p.stem for p in (ctx.root / "decisions").glob("D-*.md")}
    out = []
    for p in paths:
        c = cardlib.parse_card(p.name, read(p))
        cardlib.validate(c, ctx.lanes, ctx.manifest.project, ctx.manifest.restricted, ctx.lanes.get("external"),
                         known_ids=known, today=today())
        for e in c.errors:
            ctx.report.err(f"inbox/{p.name}: {e}")
        for w in c.warnings:
            ctx.report.warn(f"inbox/{p.name}: {w}")
        out.append(c)
    if not only and not (inbox / "_TEMPLATE.md").exists():
        ctx.report.err("inbox/_TEMPLATE.md is missing (contract rule 5 points to it)")
    return out


def contract_text(brain_ref: str) -> str:
    return read(SCHEMA_DIR / "contract-v1.md").replace("{brain}", brain_ref)


def check_rules_files(root: Path, report: Report, brain_ref: str | None = None) -> None:
    """AGENTS.md is the source; CLAUDE.md is exactly the wrapper (plan 5.1). Also used for code repos."""
    a, c = root / "AGENTS.md", root / "CLAUDE.md"
    if not a.exists():
        report.err("AGENTS.md is missing")
    else:
        text = read(a)
        n, size = len(text.splitlines()), len(text.encode())
        if n >= AGENTS_MAX_LINES or size >= AGENTS_MAX_BYTES:
            report.err(f"AGENTS.md is {n} lines / {size} bytes: the budget is under {AGENTS_MAX_LINES} lines and 16 KiB")
        block = re.search(r"## Brain Contract v1 \(every agent, every tool\)\n(?:.+\n?)+?(?=\n##|\n<!--|\Z)", text)
        if not block:
            report.err("AGENTS.md has no '## Brain Contract v1' block")
        else:
            got = block.group(0).strip()
            m = re.search(r"READ ORDER: this file → (.+?)/index\.md", got)
            want = contract_text(m.group(1) if m else (brain_ref or ".")).strip()
            if got != want:
                report.err("AGENTS.md: the Brain Contract v1 block differs from brain-tools schema/contract-v1.md (it must be verbatim)")
    if not c.exists():
        report.err("CLAUDE.md is missing (exactly '@AGENTS.md' plus an optional '## Claude Code only' part)")
    else:
        lines = [ln for ln in read(c).splitlines()]
        body = [ln for ln in lines if ln.strip()]
        if not body or body[0].strip() != "@AGENTS.md":
            report.err("CLAUDE.md must start with the line '@AGENTS.md'")
        heads = [ln for ln in body[1:] if ln.startswith("#")]
        if body[1:] and (not heads or heads[0].strip() != "## Claude Code only" or len([h for h in heads if h.startswith("## ")]) > 1):
            report.err("CLAUDE.md may hold only '@AGENTS.md' and one '## Claude Code only' part")


def check_workflows(ctx: Ctx) -> None:
    wf = ctx.root / ".github" / "workflows"
    for p in sorted(wf.glob("*.y*ml")) if wf.exists() else []:
        for i, line in enumerate(read(p).splitlines(), 1):
            mm = re.match(r"^\s*-?\s*uses:\s*([^\s#]+)", line)
            if not mm or mm.group(1).startswith("./"):
                continue
            ref = mm.group(1).split("@")[-1] if "@" in mm.group(1) else ""
            if not re.fullmatch(r"[0-9a-f]{40}", ref):
                ctx.report.err(f".github/workflows/{p.name}:{i}: action {mm.group(1)} is not pinned to a full commit SHA (plan 14.8)")
        if "pull_request_target" in read(p):
            ctx.report.err(f".github/workflows/{p.name}: never use pull_request_target (plan 14.8)")
        if re.search(r"secrets\.(?!GITHUB_TOKEN)", read(p)):
            ctx.report.err(f".github/workflows/{p.name}: brain repos hold no secrets; secrets live only in brain-runner")


def check_old_paths(ctx: Ctx) -> None:
    olds = ctx.manifest.data.get("old_paths") or []
    if not olds:
        return
    for rel in ctx.md_files():
        if rel.startswith(("raw/", "log/")) or rel == "schema/migration-map.yaml":
            continue
        text = read(ctx.root / rel)
        for o in olds:
            if re.search(r"(?<![\w/.-])" + re.escape(o), text):
                ctx.report.err(f"{rel}: still names the old path '{o}' (repoint it, plan 16.0 step 5)")


def check_raw_append_only(ctx: Ctx, base: str) -> None:
    try:
        # --relative: brain-relative paths when the brain is a sub-folder of its repo (ContechOS: brain/)
        out = (git(ctx.root, "diff", "--name-status", "--relative", f"{base}...HEAD")
               + git(ctx.root, "diff", "--name-status", "--relative", "HEAD"))
    except RuntimeError as e:
        ctx.report.warn(f"raw/ append-only check skipped: {e}")
        return
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0][0] in "MDR" and parts[1].startswith("raw/"):
            ctx.report.err(f"{parts[1]}: raw/ is append-only; existing files are never edited, moved or deleted")


def check_structure(ctx: Ctx) -> None:
    need = ["AGENTS.md", "CLAUDE.md", "index.md", "schema/lanes.yaml", "schema/brain.manifest.yaml", "decisions",
            "inbox", "evals/golden-questions.yaml"]
    if not ctx.manifest.restricted:
        need += ["wiki/people/team.md", "wiki/glossary.md", "decisions/open.md"]
    for n in need:
        if not (ctx.root / n).exists():
            ctx.report.err(f"{n} is missing (template layout, plan 4.1)")
    lanes = ctx.lanes["lanes"]
    for name, spec in lanes.items():
        for k in ("owner", "decider", "access"):
            if not (spec or {}).get(k):
                ctx.report.err(f"schema/lanes.yaml: lane {name} has no {k}")
        if (spec or {}).get("decider") and spec["decider"] not in ROLES:
            ctx.report.err(f"schema/lanes.yaml: lane {name} decider must be a role")
    idx = ctx.root / "index.md"
    if idx.exists():
        n = len(read(idx).splitlines())
        if n > 150:
            ctx.report.warn(f"index.md is {n} lines (budget 150, plan 12.4)")


def _anchors(ctx: Ctx, rel: str) -> set[str]:
    """The anchors brain-sync actually sends: a superseded or rejected decision goes in as one #stub only."""
    _meta, body = split_frontmatter(read(ctx.root / rel))
    if rel.startswith("decisions/D-") and (_meta or {}).get("status") in ("superseded", "rejected"):
        return {"stub"}
    prefixes = ctx.manifest.data.get("rule_prefixes") or []
    return {sec.anchor for sec in split_sections(rel, body, prefixes, rel.startswith("wiki/rules/"))}


def check_golden(ctx: Ctx) -> None:
    p = ctx.root / "evals" / "golden-questions.yaml"
    if not p.exists():
        return
    data = load_yaml(p) or {}
    qs = data.get("questions") or []
    kinds = {"exact-id", "single-fact", "multi-hop", "temporal", "superseded-trap", "not-in-brain", "cross-project",
             "permission-probe", "poisoning-canary", "decision-lookup", "area-overview", "conventions", "count"}
    seen = set()
    for q in qs:
        qid = q.get("id")
        if qid in seen:
            ctx.report.err(f"evals/golden-questions.yaml: duplicate id {qid}")
        seen.add(qid)
        if q.get("type") not in kinds:
            ctx.report.err(f"evals/golden-questions.yaml: {qid} type {q.get('type')!r} unknown")
        for key in ("question", "expect"):
            if not q.get(key):
                ctx.report.err(f"evals/golden-questions.yaml: {qid} has no {key}")
        for sec in q.get("sections") or []:
            rel, _, anchor = str(sec).partition("#")
            if not (ctx.root / rel).exists():
                ctx.report.err(f"evals/golden-questions.yaml: {qid} cites {sec}, which does not exist")
            elif anchor and anchor not in _anchors(ctx, rel):
                ctx.report.err(f"evals/golden-questions.yaml: {qid} cites {sec}: not a synced section of {rel}"
                               + (" (superseded decisions are synced as #stub only)" if _anchors(ctx, rel) == {"stub"} else ""))


# ------------------------------------------------------------ lane spec v2 ---
LANE_DIRS = {"facts": "facts/", "procedures": "procedures/", "areas": "areas/"}
LANE_DIR_DOC_TYPE = {"procedures": "procedure"}   # areas/ and facts/ take the doc_type of what they hold
HAND_MAX_LINES = 300


def lane_spec(ctx: Ctx) -> tuple[int, set[str]]:
    """(version, lanes whose v2 shape gaps are errors). No lane_spec in the manifest = v1, nothing enforced."""
    spec = ctx.manifest.data.get("lane_spec")
    if not spec:
        return 1, set()
    if not isinstance(spec, dict):
        spec = {"version": spec, "enforce": []}
    version = int(spec.get("version") or 1)
    enforce = spec.get("enforce") or []
    lanes = set(ctx.lanes["lanes"])
    if enforce == "all":
        return version, lanes
    for x in enforce:
        if x not in lanes:
            ctx.report.err(f"schema/brain.manifest.yaml: lane_spec enforce names {x!r}, which is not in schema/lanes.yaml")
    return version, set(enforce) & lanes


def lane_folders(ctx: Ctx) -> dict[str, dict]:
    """Lanes that own a folder (path ending in '/'); sublanes pointing at one file are not lane folders."""
    return {n: s or {} for n, s in ctx.lanes["lanes"].items() if str((s or {}).get("path", "")).endswith("/")}


def is_ids_page(rel: str, ctx: Ctx) -> bool:
    return any(rel == s["path"] + "ids.md" for s in lane_folders(ctx).values())


def lane_shape_gaps(ctx: Ctx, name: str, spec: dict, version: int) -> list[str]:
    gaps, root, path = [], ctx.root, spec["path"]
    sp = root / path / "summary.md"
    if not sp.exists():
        gaps.append(f"no {path}summary.md (1-3 line summary, '## What lives here', '## Consumers')")
    else:
        meta, body = split_frontmatter(read(sp))
        if (meta or {}).get("doc_type") != "summary":
            gaps.append(f"{path}summary.md: doc_type must be summary")
        secs = split_sections(path + "summary.md", body)
        anchors = {s.anchor for s in secs}
        lead = next((s for s in secs if s.anchor == "summary"), None)
        n = len([ln for ln in (lead.text if lead else "").splitlines()
                 if ln.strip() and not ln.lstrip().startswith(("#", "<!--"))])
        if not 1 <= n <= 3:
            gaps.append(f"{path}summary.md: the summary before the first '##' is {n} lines (1 to 3)")
        for want in ("what-lives-here", "consumers"):
            if want not in anchors:
                gaps.append(f"{path}summary.md: no '## {want.replace('-', ' ').capitalize()}' section")
        if "glossary.md" not in body:
            gaps.append(f"{path}summary.md: does not link the glossary (glossary.md)")
    if version < 2:
        gaps.append(f"no generated {path}ids.md (the brain is on lane spec v1)")
    if not spec.get("consumers"):
        gaps.append("its line in schema/lanes.yaml names no consumers")
    dirs = {**LANE_DIRS, **(spec.get("dirs") or {})}
    for kind, want in LANE_DIR_DOC_TYPE.items():
        d = root / path / dirs[kind]
        for p in sorted(d.rglob("*.md")) if d.is_dir() else []:
            rel = p.relative_to(root).as_posix()
            dt = (ctx.pages.get(rel) or {}).get("doc_type")
            if dt and dt != want:
                gaps.append(f"{rel}: pages in {kind} ({dirs[kind]}) are doc_type {want}, not {dt}")
    for rel, meta in ctx.pages.items():
        if rel.startswith(path) and not meta.get("source") and not is_ids_page(rel, ctx):
            n = len(read(root / rel).splitlines())
            if n > HAND_MAX_LINES:
                gaps.append(f"{rel}: {n} lines; a hand-written page stays under {HAND_MAX_LINES} (split it, plan 6.4)")
    return gaps


def check_lane_shape(ctx: Ctx) -> None:
    """Lane spec v2 (schema/lane-spec-v2.md): warnings for every lane, errors for the lanes a brain enforces."""
    if ctx.manifest.restricted:
        return
    version, enforced = lane_spec(ctx)
    for name, spec in lane_folders(ctx).items():
        gaps = lane_shape_gaps(ctx, name, spec, version)
        if name in enforced:
            for g in gaps:
                ctx.report.err(f"lane {name} (lane spec v2): {g}")
        elif gaps:
            ctx.report.warn(f"lane {name} (lane spec v2, not enforced): " + "; ".join(gaps))


def gen_lane_ids(ctx: Ctx) -> dict[str, str]:
    """ids.md per lane folder: every page, rule and decision ID of the lane → file#anchor (lane spec v2)."""
    version, _ = lane_spec(ctx)
    if version < 2 or ctx.manifest.restricted:
        return {}
    m, out = ctx.manifest, {}
    for name, spec in lane_folders(ctx).items():
        rel_out = spec["path"] + "ids.md"
        pages = sorted((meta.get("id", ""), meta.get("title", rel), rel) for rel, meta in ctx.pages.items()
                       if meta.get("lane") == name and rel != rel_out)
        lane_rels = {rel for rel, meta in ctx.pages.items() if meta.get("lane") == name}
        rules: dict[str, list] = {}
        for rid, i in ctx.rules.items():
            if i["rel"] in lane_rels:
                rules.setdefault(rid.rsplit("-", 1)[0], []).append((rid, i))
        decs = [(did, meta) for did, meta in ctx.decisions.items() if meta.get("lane") == name]
        title = name.capitalize()
        fm = ["---", f"id: {(m.prefix + '-') if m.prefix else ''}IDS-{name.upper()}", f'title: "{title} lane: ID index"',
              f"project: {m.project}", f"lane: {name}", "sublane: null", "doc_type: index", "areas: []",
              f"access: {spec.get('access', 'team')}", f"owner: {spec.get('owner', 'lead-dev')}", "status: canonical",
              "audience: internal", "last_reviewed: null", "review_every_days: 90", "links_to: []", "source: null",
              "source_sha: null", "ingest: true", "---"]
        body = [f"# {title} lane: ID index", "",
                f"Every ID in the {name} lane (pages, rules, decisions and their old references) and the file and section that holds it.",
                "Made by brain-tools `check.py` (lane spec v2) each time it runs; do not edit by hand.",
                (f"The lane itself: `{spec['path']}summary.md`." if (ctx.root / spec["path"] / "summary.md").exists()
                 else "The lane has no summary.md yet (lane spec v2).") + " Words: `wiki/glossary.md`.", ""]
        body += ["## Pages", "", "| ID | Title | Where |", "|---|---|---|"]
        body += [f"| {pid} | {t} | `{rel}` |" for pid, t, rel in pages] or ["| – | none yet | – |"]

        def rkey(x):
            return int(x[0].rsplit("-", 1)[1])
        for prefix in sorted(rules):
            body += ["", f"## Rules: {prefix}", "", "| ID | Title | Status | Where |", "|---|---|---|---|"]
            for rid, i in sorted(rules[prefix], key=rkey):
                body.append(f"| {rid} | {i['title']} | {i['status']} | `{i['rel']}#{rid.lower()}` |")
        blocks: dict[int, list] = {}
        for did, meta in decs:
            mm = re.search(r"(\d+)$", did)
            blocks.setdefault((int(mm.group(1)) // 50) * 50 if mm else 0, []).append((did, meta))
        for start in sorted(blocks):
            body += ["", f"## Decisions {start:03d}-{start + 49:03d}", "",
                     "| ID | Title | Status | Old references | Where |", "|---|---|---|---|---|"]
            for did, meta in sorted(blocks[start], key=lambda x: x[0]):
                stub = bool(meta.get("stub"))
                st = meta.get("status", "")
                t = "restricted: see restricted brain" if stub else str(meta.get("title", "")).replace("|", "/")
                if st == "superseded" and meta.get("superseded_by"):
                    t += f" (superseded by {meta['superseded_by']})"
                aliases = [] if stub else [str(a) for a in (meta.get("aliases") or [])]
                anchors = _anchors(ctx, meta["_rel"])
                anchor = "decision" if "decision" in anchors else sorted(anchors)[0] if anchors else "summary"
                body.append(f"| {did} | {t} | {st} | {', '.join(aliases) or '–'} | `{meta['_rel']}#{anchor}` |")
        out[rel_out] = "\n".join(fm) + "\n" + "\n".join(body) + "\n"
    return out


def run_project_checks(ctx: Ctx) -> None:
    for p in sorted((ctx.root / "schema" / "checks").glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"projcheck_{p.stem}", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        mod.check(ctx)


# ------------------------------------------------------------- generators ---
def summary_line(body: str) -> str:
    for sec in split_sections("x", body):
        if sec.anchor == "summary":
            for ln in sec.text.splitlines():
                s = ln.strip()
                if s and not s.startswith(("#", ">", "|", "<!--")):
                    s = re.sub(r"\*\*|`", "", s)
                    return s[:117] + "…" if len(s) > 120 else s
    return ""


def gen_index(ctx: Ctx, texts: dict[str, str] | None = None) -> dict[str, str]:
    """index.md's page table and the decisions and rules indexes; texts = pages generated in this run, not yet on disk."""
    out: dict[str, str] = {}
    lanes = list(ctx.lanes["lanes"])
    rows = ["| Lane | Page | ID | Summary |", "|---|---|---|---|"]
    by_lane: dict[str, list] = {}
    for rel, meta in ctx.pages.items():
        by_lane.setdefault(meta.get("lane", "?"), []).append((rel, meta))
    for lane in lanes + sorted(set(by_lane) - set(lanes)):
        for rel, meta in sorted(by_lane.get(lane, [])):
            _m, body = split_frontmatter((texts or {}).get(rel) or read(ctx.root / rel))
            rows.append(f"| {lane} | [{meta.get('title', rel)}]({rel}) | {meta.get('id', '')} | {summary_line(body)} |")
    block = GEN_START + "\n_Made by `check.py`; do not edit between these markers._\n\n" + "\n".join(rows) + "\n" + GEN_END
    idx = ctx.root / "index.md"
    if idx.exists():
        text = read(idx)
        if GEN_START in text and GEN_END in text:
            out["index.md"] = re.sub(re.escape(GEN_START) + r".*?" + re.escape(GEN_END), lambda _m: block, text, flags=re.S)
    # decisions/index.md
    drows = ["| ID | Title | Status | Lane | Decider | Decided | Supersedes |", "|---|---|---|---|---|---|---|"]

    def dkey(d):
        mm = re.search(r"(\d+)$", d)
        return int(mm.group(1)) if mm else 0
    for did in sorted(ctx.decisions, key=dkey):
        meta = ctx.decisions[did]
        title = "restricted: see restricted brain" if meta.get("stub") else meta.get("title", "")
        sup = ", ".join(meta.get("supersedes") or []) or "–"
        drows.append(f"| [{did}]({did}.md) | {title} | {meta.get('status')} | {meta.get('lane')} | {meta.get('decider')} | {str(meta.get('decided_at', ''))[:10]} | {sup} |")
    out["decisions/index.md"] = ("# Decisions index\n\nGENERATED by `check.py`, do not edit. One file per decision in this folder; "
                                 "open questions are in `open.md`.\n\n" + "\n".join(drows) + "\n")
    if ctx.rules:
        rrows = ["| Rule | Title | Status | Audience | Page |", "|---|---|---|---|---|"]

        def rkey(x):
            a, b = x.rsplit("-", 1)
            return (a, int(b))
        for rid in sorted(ctx.rules, key=rkey):
            i = ctx.rules[rid]
            rrows.append(f"| {rid} | {i['title']} | {i['status']} | {i['audience']} | [{Path(i['rel']).name}]({Path(i['rel']).name}) |")
        out["wiki/rules/index.md"] = ("# Rules index\n\nGENERATED by `check.py`, do not edit. Each rule keeps its own status and audience.\n\n"
                                      + "\n".join(rrows) + "\n")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root")
    ap.add_argument("--base")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--cards", nargs="*")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve() if a.root else find_brain_root()
    report = Report()
    ctx = Ctx(root, report)
    if a.cards:
        check_cards(ctx, a.cards)
        report.print("cards")
        return 0 if report.ok else 1
    check_structure(ctx)
    check_rules_files(root, report, ".")
    check_pages(ctx)
    check_decisions(ctx)
    check_rules(ctx)
    check_links(ctx)
    check_state(ctx)
    check_cards(ctx)
    check_ingest(ctx)
    check_workflows(ctx)
    check_old_paths(ctx)
    check_golden(ctx)
    check_lane_shape(ctx)
    if a.base:
        check_raw_append_only(ctx, a.base)
    run_project_checks(ctx)
    gen = {}
    if report.ok:
        gen = gen_lane_ids(ctx)
        for rel, text in gen.items():  # list a new ID index in index.md in the same run (one run is enough)
            ctx.pages[rel] = split_frontmatter(text)[0] or {}
        gen = {**gen_index(ctx, gen), **gen}
    for rel, text in gen.items():
        cur = read(root / rel) if (root / rel).exists() else ""
        if cur != text:
            if a.no_write:
                report.err(f"{rel} is out of date: run check.py locally and commit the result")
            else:
                (root / rel).write_text(text, encoding="utf-8")
                if not a.quiet:
                    print(f"  wrote {rel}")
    if a.quiet:
        report.warnings = [w for w in report.warnings if "review due" not in w and "last_reviewed is empty" not in w]
    report.print(root.name)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
