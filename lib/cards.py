"""Decision cards: parse, validate, route (plan 7.2, 7.5, 7.8). Used by check.py and the nightly scan."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import datetime as dt

from brainlib import DECISION_ID, load_json, scan_text, split_frontmatter

SPEC = load_json("card.json")
_BODY_FIELDS = {"decision": "decision", "why": "why", "rejected": "rejected"}


@dataclass
class Card:
    path: str
    meta: dict
    body: str
    fields: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ulid(self) -> str:
        m = re.search(r"_([0-9A-Za-z]{6,32})\.md$", self.path)
        return m.group(1) if m else self.path

    @property
    def ok(self) -> bool:
        return not self.errors


_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})(T\d{2}:\d{2}(:\d{2})?Z)?$")


def _iso_day(v) -> dt.date | None:
    m = _ISO.match(str(v))
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def temporal_problems(f: dict, known_ids: set[str] | None, active: bool, today: dt.date) -> tuple[list[str], list[str]]:
    """valid_from / valid_to / superseded_by / confirmed on a card or decision (P6.7). Returns (errors, warnings).
    known_ids None skips the existence check for superseded_by (the nightly scan has no decision list)."""
    errs, warns, days = [], [], {}
    for key in ("valid_from", "valid_to"):
        v = f.get(key)
        if v in (None, ""):
            continue
        days[key] = _iso_day(v)
        if days[key] is None:
            errs.append(f"{key}: {v!r} is not an ISO date (YYYY-MM-DD or UTC ISO-8601)")
    if days.get("valid_from") and days.get("valid_to") and days["valid_to"] < days["valid_from"]:
        errs.append(f"valid_to {f['valid_to']} is before valid_from {f['valid_from']}")
    sup = f.get("superseded_by")
    if sup not in (None, "", []):
        if not isinstance(sup, str) or not DECISION_ID.fullmatch(sup):
            errs.append(f"superseded_by: {sup!r} must be one decision ID (D-OL-042)")
        elif known_ids is not None and sup not in known_ids and not sup.startswith("D-ORG-"):
            errs.append(f"superseded_by names {sup}, which does not exist")
    if "confirmed" in f and f["confirmed"] is not None and not isinstance(f["confirmed"], bool):
        errs.append(f"confirmed: {f['confirmed']!r} must be true or false")
    if active and days.get("valid_to") and days["valid_to"] < today:
        warns.append(f"valid_to {f['valid_to']} has passed but it is still active: supersede it or extend valid_to")
    return errs, warns


def parse_body(body: str) -> dict:
    out, cur, buf = {}, None, []
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if cur:
                out[cur] = "\n".join(buf).strip()
            key = m.group(1).strip().lower()
            cur, buf = _BODY_FIELDS.get(key), []
            continue
        if cur:
            buf.append(line)
    if cur:
        out[cur] = "\n".join(buf).strip()
    return out


def parse_card(path: str, text: str) -> Card:
    meta, body = split_frontmatter(text)
    card = Card(path, meta or {}, body)
    if meta is None:
        card.errors.append("no frontmatter block (--- ... ---)")
        return card
    card.fields = {**meta, **{k: v for k, v in parse_body(body).items() if v}}
    return card


def validate(card: Card, lanes: dict | None, project: str | None, restricted_repo: bool = False,
             external_ids: list[str] | None = None, known_ids: set[str] | None = None,
             today: dt.date | None = None) -> Card:
    """Check a card. Mutates card.fields to force kind: proposal where the plan requires it."""
    f = card.fields
    if card.errors:
        return card
    name = Path(card.path).name
    if not re.match(SPEC["filename"], name):
        card.errors.append(f"file name must look like 2026-12-16T0502Z_<tool>_<ULID>.md (got {name})")
    for req in SPEC["required"]:
        if f.get(req) in (None, "", []):
            card.errors.append(f"missing field: {req}")
    if f.get("id") not in (None, "new"):
        card.errors.append("id must be 'new': the bot assigns D-<P>-NNN at merge")
    if f.get("scope") in SPEC["rejected_scopes"]:
        card.errors.append("scope: asset is a one-off piece of work, not a decision: note it in that job's notes, no card")
    for key, allowed in SPEC["enums"].items():
        v = f.get(key)
        if v not in (None, "") and v not in allowed:
            card.errors.append(f"{key}: {v!r} is not one of {allowed}")
    for key, limit in SPEC["max_field_chars"].items():
        if isinstance(f.get(key), str) and len(f[key]) > limit:
            card.errors.append(f"{key} is longer than {limit} characters")
    if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?Z$", str(f.get("decided_at", ""))):
        card.errors.append("decided_at must be UTC ISO-8601, e.g. 2026-12-16T05:02:00Z")
    if project and f.get("project") not in (None, project) and not restricted_repo and f.get("scope") != "company":
        card.errors.append(f"project {f.get('project')!r} does not match this brain ({project})")
    if f.get("access") == "leads" and not restricted_repo:
        card.errors.append("access: leads cards go to restricted-brain/inbox/, never a normal brain")
    for ref in (f.get("supersedes") or []):
        if not re.match(r"^[A-Z]{1,5}(-[A-Z0-9]+)+$", str(ref)):
            card.errors.append(f"supersedes: {ref!r} is not a decision, rule or page ID (D-OL-042, REF-3, CX-BRAND)")
    t_errs, t_warns = temporal_problems(f, known_ids, not f.get("superseded_by"), today or dt.date.today())
    card.errors += t_errs
    card.warnings += t_warns
    lanes_map = (lanes or {}).get("lanes", {})
    if lanes_map and f.get("lane") and f["lane"] not in lanes_map:
        card.errors.append(f"lane {f['lane']!r} is not in schema/lanes.yaml")
    text = "\n".join(str(v) for v in f.values() if v is not None)
    for h in scan_text(text):
        card.errors.append(f"{h.kind} pattern '{h.name}' found ({h.excerpt}): cards never hold secrets, personal data or instructions to agents")
    # authority: only the lane's decider makes a decision; everyone else proposes (7.5)
    proposer = str(f.get("proposed_by", ""))
    decider_role = lanes_map.get(f.get("lane"), {}).get("decider") if lanes_map else None
    sub = f.get("sublane")
    if sub and lanes_map:
        subs = (lanes or {}).get("sublanes") or {}
        key = sub if sub in subs else f"{f.get('lane')}.{sub}"
        if key in subs:
            decider_role = subs[key].get("decider") or decider_role
        else:
            card.errors.append(f"sublane {sub!r} is not in schema/lanes.yaml")
    is_external = proposer.startswith("external:") or proposer.split("@")[0] in (external_ids or [])
    proposer_role = proposer.split("@")[0]
    if is_external:
        if f.get("kind") != "proposal":
            card.notes.append("external proposer: kind forced to proposal")
        f["kind"] = "proposal"
        if not proposer.startswith("external:"):
            f["proposed_by"] = "external:" + proposer
    elif decider_role and f.get("decider") != decider_role:
        card.notes.append(f"decider should be {decider_role} for lane {f.get('lane')}: routed there")
        f["decider"] = decider_role
    if not is_external and decider_role and proposer_role != decider_role and f.get("kind") == "decision":
        card.notes.append(f"{proposer_role or 'unknown'} is not the {f.get('lane')} decider: kind set to proposal")
        f["kind"] = "proposal"
    if re.search(SPEC["brand_terms"], f"{f.get('title', '')} {f.get('decision', '')}"):
        if not f.get("supersedes"):
            card.errors.append("brand-wide card (logo, palette, fonts, tone) must name what it replaces in supersedes:")
        f["brand_wide"] = True
    return card


def dedupe_key(card: Card) -> str:
    words = re.findall(r"[a-z0-9]+", f"{card.fields.get('title', '')}".lower())
    stop = {"the", "a", "an", "to", "of", "for", "and", "in", "on", "we", "use", "is", "be", "with"}
    return f"{card.fields.get('lane', '')}:" + "-".join(sorted(w for w in words if w not in stop))[:120]


def route(card: Card) -> str:
    """Which repo the card belongs to: 'restricted', 'org' or 'project'."""
    if card.fields.get("access") == "leads":
        return "restricted"
    if card.fields.get("scope") == "company":
        return "org"
    return "project"
