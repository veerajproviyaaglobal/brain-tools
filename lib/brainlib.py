"""Shared pieces for every brain tool: paths, frontmatter, patterns, manifest, sections, header lines.

Standard library only (PyYAML is used when present). Every tool in bin/ imports this.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from yamlmini import dump as yaml_dump
from yamlmini import load as yaml_load

TOOLS_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = TOOLS_ROOT / "schema"
TOOLS_VERSION = (TOOLS_ROOT / "VERSION").read_text().strip() if (TOOLS_ROOT / "VERSION").exists() else "0.0.0"

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

ACCESS = ("all", "team", "leads")
ROLES = ("founder", "lead-dev", "senior-dev", "design", "marketing", "ops")
PAGE_STATUS = ("canonical", "draft", "superseded", "archived")
DECISION_STATUS = ("proposed", "accepted", "rejected", "superseded")
AUDIENCE = ("public", "partner", "rider", "internal")
FOUR_STATES = ("designed", "in code", "deployed", "verified")
STRUCTURAL = ("index.md", "decisions/index.md", "wiki/rules/index.md")
DECISION_ID = re.compile(r"\bD-[A-Z]{2,5}-\d{3,}\b")


# ---------------------------------------------------------------- files ---
def read(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def load_json(name: str) -> dict:
    return json.loads(read(SCHEMA_DIR / name))


def load_yaml(path: Path):
    return yaml_load(read(path)) if Path(path).exists() else None


def find_brain_root(start: Path | None = None) -> Path:
    p = Path(start or os.getcwd()).resolve()
    for cand in [p, *p.parents]:
        if (cand / "schema" / "brain.manifest.yaml").exists():
            return cand
    raise SystemExit(f"not inside a brain (no schema/brain.manifest.yaml above {p})")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def utc_iso(t: dt.datetime | None = None) -> str:
    return (t or utc_now()).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> dt.date:
    return dt.datetime.now(IST).date()


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def md5(text: str) -> str:
    """Cognee's contentHash is the md5 of the stored text: used to match items with no LLM."""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def git(root: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


# ---------------------------------------------------------- frontmatter ---
_FM = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def split_frontmatter(text: str) -> tuple[dict | None, str]:
    m = _FM.match(text)
    if not m:
        return None, text
    meta = yaml_load(m.group(1)) or {}
    if not isinstance(meta, dict):
        return None, text
    return meta, text[m.end():]


def join_frontmatter(meta: dict, body: str) -> str:
    return "---\n" + yaml_dump(meta) + "---\n" + body.lstrip("\n")


# -------------------------------------------------------------- patterns ---
def _compile(expr: str) -> re.Pattern:
    return re.compile(expr)


_PATTERNS = load_json("patterns.json")
PII = {k: _compile(v) for k, v in _PATTERNS["pii"].items()}
PII_ALLOW = [_compile(v) for v in _PATTERNS["pii_allow"]]
SECRET = {k: _compile(v) for k, v in _PATTERNS["secret"].items()}
INJECTION = {k: _compile(v) for k, v in _PATTERNS["injection"].items()}


@dataclass
class Hit:
    kind: str      # pii | secret | injection
    name: str
    line: int
    excerpt: str


def _mask(s: str) -> str:
    s = s.strip()
    return s[:3] + "…" + s[-2:] if len(s) > 6 else "…"


def scan_text(text: str, kinds=("pii", "secret", "injection"), allow: list[str] | None = None) -> list[Hit]:
    """Find PII, secrets and agent-aimed text. Excerpts are masked so a report never repeats a secret."""
    hits: list[Hit] = []
    allow_res = PII_ALLOW + [re.compile(a) for a in (allow or [])]
    groups = {"pii": PII, "secret": SECRET, "injection": INJECTION}
    for kind in kinds:
        for name, rx in groups[kind].items():
            for m in rx.finditer(text):
                frag = m.group(0)
                if kind == "pii" and any(a.search(frag) for a in allow_res):
                    continue
                if kind == "pii" and name == "aadhaar_like" and re.search(r"\d{4}-\d{2}-\d{2}", text[max(0, m.start() - 3):m.end() + 3]):
                    continue
                if kind == "secret" and name == "password_assignment" and re.search(r"(?i)(<|\$\{|example|placeholder|xxxx|\*\*\*|redacted|your[_-])", frag):
                    continue
                line = text.count("\n", 0, m.start()) + 1
                hits.append(Hit(kind, name, line, _mask(frag)))
    return hits


# -------------------------------------------------------------- manifest ---
def glob_to_re(pattern: str) -> re.Pattern:
    """Glob with ** (any depth, including none), * (one segment) and ?."""
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


@dataclass
class Manifest:
    root: Path
    data: dict

    @property
    def project(self) -> str:
        return self.data["project"]

    @property
    def prefix(self) -> str:
        return self.data.get("prefix", "")

    @property
    def restricted(self) -> bool:
        return bool(self.data.get("restricted", False))

    def rule(self, rel: str) -> dict | None:
        """The include rule that matches rel (first match wins), or None if excluded / not listed."""
        if any(glob_to_re(x).match(rel) for x in self.data.get("exclude", [])):
            return None
        for inc in self.data.get("include", []):
            if glob_to_re(inc["path"]).match(rel):
                return inc
        return None

    def files(self) -> list[str]:
        out = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and ".git" not in p.parts:
                rel = p.relative_to(self.root).as_posix()
                if self.rule(rel) is not None:
                    out.append(rel)
        return out


def load_manifest(root: Path) -> Manifest:
    data = load_yaml(root / "schema" / "brain.manifest.yaml")
    if not data or "project" not in data:
        raise SystemExit("schema/brain.manifest.yaml is missing or has no project")
    return Manifest(root, data)


def load_lanes(root: Path) -> dict:
    data = load_yaml(root / "schema" / "lanes.yaml") or {}
    data.setdefault("lanes", {})
    data.setdefault("sublanes", {})
    data.setdefault("external", [])
    return data


def load_tags() -> dict:
    return load_yaml(SCHEMA_DIR / "tags.yaml")


# -------------------------------------------------------------- sections ---
def slug(title: str) -> str:
    s = title.strip().lower()
    s = re.sub(r"[`*_~\[\]()<>]", "", s)
    s = re.sub(r"[^\w\s-]", "", s, flags=re.U)
    return re.sub(r"\s+", "-", s).strip("-") or "section"


@dataclass
class Section:
    rel: str           # file path
    anchor: str        # slug, or "summary" for the text before the first H2
    title: str
    text: str          # markdown of this section only (heading included)

    @property
    def key(self) -> str:
        return f"{self.rel}#{self.anchor}"


def split_sections(rel: str, body: str, rule_prefixes: list[str] | None = None, is_rule_page: bool = False) -> list[Section]:
    """Split a page at H2 headings; rule pages split at each '### <RULE-ID>' heading too.

    The text before the first H2 (title and 3-line summary) becomes the 'summary' section.
    """
    rule_head = None
    if is_rule_page and rule_prefixes:
        rule_head = re.compile(rf"^###\s+((?:{'|'.join(map(re.escape, rule_prefixes))})-\d+)\b(.*)$")
    sections: list[Section] = []
    cur_title, cur_anchor, buf = "summary", "summary", []
    seen: dict[str, int] = {}
    in_code = False

    def flush():
        text = "\n".join(buf).strip()
        if text:
            a = cur_anchor
            if a in seen:
                seen[a] += 1
                a = f"{a}-{seen[a]}"
            else:
                seen[a] = 0
            sections.append(Section(rel, a, cur_title, text))

    for line in body.splitlines():
        if line.startswith("```"):
            in_code = not in_code
        if not in_code and line.startswith("## "):
            flush()
            cur_title = line[3:].strip()
            cur_anchor, buf = slug(cur_title), [line]
            continue
        if not in_code and rule_head:
            m = rule_head.match(line)
            if m:
                flush()
                cur_title = m.group(1) + m.group(2)
                cur_anchor, buf = m.group(1).lower(), [line]
                continue
        buf.append(line)
    flush()
    return sections


def tier_for(rel: str) -> str:
    return "T3" if rel.startswith("raw/") else "T1"


def tags_for(meta: dict, project: str, rel: str, doc_type: str | None = None) -> list[str]:
    tags = [f"project:{project}"]
    if meta.get("lane"):
        tags.append(f"lane:{meta['lane']}")
    if meta.get("sublane"):
        tags.append(f"sub:{meta['sublane']}")
    for a in meta.get("areas") or []:
        tags.append(f"area:{a}")
    d = doc_type or meta.get("doc_type")
    if d:
        tags.append(f"doc:{d}")
    if meta.get("status"):
        tags.append(f"status:{meta['status']}")
    tags.append(f"tier:{tier_for(rel)}")
    return tags


def header_line(meta: dict, section: Section, project: str, commit: str, doc_type: str | None = None) -> str:
    """The code-made first line of every item (plan 11.3). No LLM."""
    pid = meta.get("id") or section.rel
    parts = [
        f"{pid} §{section.anchor}",
        f"project:{project}",
        f"lane:{meta.get('lane') or 'index'}",
        f"doc:{doc_type or meta.get('doc_type') or 'index'}",
        f"status:{meta.get('status') or 'canonical'}",
        f"access:{meta.get('access') or 'team'}",
        f"tier:{tier_for(section.rel)}",
        f"reviewed {meta.get('last_reviewed') or 'never'}",
        f"commit {commit[:7]}",
        f"source {section.key}",
    ]
    return "[" + " | ".join(parts) + "]"


def superseded_stub(meta: dict, rel: str, project: str, commit: str) -> str:
    sid = meta.get("id", rel)
    by = meta.get("superseded_by") or "a later decision"
    when = meta.get("valid_to") or "an unknown date"
    head = header_line({**meta, "status": "superseded"}, Section(rel, "stub", sid, ""), project, commit, "decision")
    return f"{head}\nSUPERSEDED on {when} by {by}. Do not use. {sid}: {meta.get('title', '')}"


# ---------------------------------------------------------- decision IDs ---
def decision_files(root: Path) -> list[Path]:
    return sorted(p for p in (root / "decisions").glob("D-*.md"))


def next_decision_id(root: Path, prefix: str, also_taken: set[str] | None = None) -> str:
    nums = [0]
    rx = re.compile(rf"^D-{re.escape(prefix)}-(\d+)$")
    taken = {p.stem for p in decision_files(root)} | (also_taken or set())
    for t in taken:
        m = rx.match(t)
        if m:
            nums.append(int(m.group(1)))
    return f"D-{prefix}-{max(nums) + 1:03d}"


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def err(self, msg: str):
        self.errors.append(msg)

    def warn(self, msg: str):
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors

    def print(self, title: str = "check") -> None:
        for w in self.warnings:
            print(f"  warn  {w}")
        if self.errors:
            print(f"FAILED: {len(self.errors)} problem(s) in {title}")
            for e in self.errors:
                print(f"  error {e}")
        else:
            print("OK")


def fnmatch_any(rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, p) for p in patterns)
