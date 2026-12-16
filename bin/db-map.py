#!/usr/bin/env python3
"""db-map.py: build wiki/development/db-map.md from the database SCHEMA ONLY (plan 11.8).

Reads SQL migration files (applied in name order), a schema-only dump, or a Prisma schema. It never connects to
any database, never runs a query, and never copies a data statement (INSERT, COPY, UPDATE) or a seed file.

  db-map.py --project onelocal --prefix OL --source <dir|file> [--source ...] --kind sql|dump|prisma \
            --notes <db-map.notes.yaml> --out <page.md> [--areas a,b] [--title T] [--id-suffix S]
            [--write-notes] [--check]

  --check        exit 1 if the page would change (weekly lint); writes nothing
  --write-notes  add new table / function / view / enum names to the notes file (empty purpose, or the
                 schema's own COMMENT ON text); existing purposes are never changed or removed
Several --source values are applied in the order given; inside a folder, top-level *.sql files in name order
(sub-folders such as rollback/ or drafts/ are skipped). Files with "seed" in the name are ignored.
Exit codes: 0 ok, 1 --check found a change, 2 refused (secret or PII in the output) or bad input.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from brainlib import join_frontmatter, load_yaml, scan_text, split_frontmatter  # noqa: E402
from yamlmini import dump as yaml_dump  # noqa: E402

MAX_EDGES = 25
PAGE_SOFT_CAP = 200_000   # template brain.manifest.yaml max_file_bytes


# ------------------------------------------------------------------ model ---
@dataclass
class Column:
    name: str
    type: str = ""
    nullable: bool = True
    default: str | None = None
    pk: bool = False
    unique: bool = False
    fk: tuple[str, str | None] | None = None
    fk_name: str | None = None


@dataclass
class Table:
    name: str
    columns: dict[str, Column] = field(default_factory=dict)
    rls: bool = False
    external: bool = False          # only changed here; created outside these sources
    pk_name: str | None = None
    uniques: dict[str, list[str]] = field(default_factory=dict)   # constraint name -> columns


@dataclass
class Schema:
    tables: dict[str, Table] = field(default_factory=dict)
    enums: dict[str, list[str]] = field(default_factory=dict)
    views: dict[str, bool] = field(default_factory=dict)            # name -> materialized
    functions: dict[str, dict] = field(default_factory=dict)        # name -> {sigs: {arg types: {returns, definer}}}
    indexes: dict[str, dict] = field(default_factory=dict)          # name -> {table, unique, cols}
    comments: dict[str, dict[str, str]] = field(default_factory=lambda: {"tables": {}, "functions": {}, "views": {}, "enums": {}})
    skipped_data: int = 0
    seed_files: list[str] = field(default_factory=list)
    unparsed: int = 0

    def table(self, name: str, create: bool = True) -> Table | None:
        t = self.tables.get(name)
        if t is None and create:
            t = self.tables[name] = Table(name, external=True)
        return t


# ---------------------------------------------------------------- lexing ---
IDENT = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
QNAME = rf"{IDENT}(?:\s*\.\s*{IDENT})?"


def norm_name(raw: str) -> str:
    parts = [p.strip() for p in re.findall(r'"[^"]+"|[^.\s]+', raw.strip())]
    parts = [p[1:-1] if p.startswith('"') else p.lower() for p in parts]
    if len(parts) == 2 and parts[0] == "public":
        parts = parts[1:]
    return ".".join(parts)


def split_statements(text: str) -> list[tuple[str, str]]:
    """Split SQL into (statement, comment just above it). Comments are dropped from the statement text.

    Understands quotes, "identifiers", $tag$ bodies, nested /* */, psql backslash lines, and skips the data
    block after COPY ... FROM stdin.
    """
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    lead: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        at_start = not "".join(buf).strip()
        if at_start and c == "\\":                      # psql meta line (\connect, \restrict ...)
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            if at_start:
                lead.append(text[i + 2:j].strip())
            buf.append(" ")
            i = j
            continue
        if c == "/" and text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            buf.append(" ")
            i = j
            continue
        if c == "\n" and at_start and i and text[i - 1] == "\n":
            lead = []                                     # a blank line ends the comment block above
        if c in "'\"":
            j = i + 1
            while j < n:
                if text[j] == c:
                    if text[j + 1:j + 2] == c:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_]\w*)?\$", text[i:])
            if m:
                tag = m.group(0)
                j = text.find(tag, i + len(tag))
                j = n if j < 0 else j + len(tag)
                buf.append(text[i:j])
                i = j
                continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append((stmt, " ".join(x for x in lead if x)))
                if re.match(r"(?is)^COPY\b.*\bFROM\s+stdin\b", stmt):
                    j = text.find("\n\\.", i)
                    i = n if j < 0 else j + 3
                    buf, lead = [], []
                    continue
            buf, lead = [], []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append((tail, " ".join(x for x in lead if x)))
    return out


def tokens(s: str) -> list[str]:
    """Top-level tokens: quoted strings, (groups), [..], words. '::type' and '(..)' stay separate tokens."""
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c.isspace():
            i += 1
        elif c in "'\"":
            j = i + 1
            while j < n:
                if s[j] == c:
                    if s[j + 1:j + 2] == c:
                        j += 2
                        continue
                    break
                j += 1
            out.append(s[i:j + 1])
            i = j + 1
        elif c == "(":
            depth, j = 0, i
            while j < n:
                if s[j] in "'\"":
                    q, j = s[j], j + 1
                    while j < n and s[j] != q:
                        j += 1
                elif s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            out.append(s[i:j + 1])
            i = j + 1
        elif c == "$":
            m = re.match(r"\$([A-Za-z_]\w*)?\$", s[i:])
            if m:
                j = s.find(m.group(0), i + len(m.group(0)))
                j = n if j < 0 else j + len(m.group(0))
                out.append(s[i:j])
                i = j
            else:
                out.append(c)
                i += 1
        else:
            m = re.match(r"::|[^\s()'\",]+|,", s[i:])
            tok = m.group(0)
            if tok == "::":
                m2 = re.match(r"::\s*[^\s(),']+(?:\s*\([^)]*\))?(?:\[\])*", s[i:])
                tok = m2.group(0) if m2 else tok
            out.append(tok)
            i += len(tok)
    return out


def split_top(s: str, sep: str = ",") -> list[str]:
    parts, depth, buf, i, n = [], 0, [], 0, len(s)
    while i < n:
        c = s[i]
        if c in "'\"":
            j = i + 1
            while j < n and s[j] != c:
                j += 1
            buf.append(s[i:j + 1])
            i = j + 1
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_]\w*)?\$", s[i:])
            if m:
                j = s.find(m.group(0), i + len(m.group(0)))
                j = n if j < 0 else j + len(m.group(0))
                buf.append(s[i:j])
                i = j
                continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if c == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
        i += 1
    if "".join(buf).strip():
        parts.append("".join(buf).strip())
    return parts


def inner(group: str) -> str:
    return group[1:-1] if group.startswith("(") and group.endswith(")") else group


def col_list(group: str) -> list[str]:
    return [norm_name(x) for x in split_top(inner(group)) if x]


def sql_literal(tok: str) -> str:
    return tok[1:-1].replace("''", "'") if tok.startswith("'") else tok


# ------------------------------------------------------------- defaults ---
_SAFE_WORD = re.compile(r"[A-Za-z_][\w .:/-]{0,40}")
_SAFE_KEYWORDS = {"true", "false", "null", "current_timestamp", "current_date", "current_time", "current_user",
                  "localtimestamp", "localtime", "session_user"}


def safe_default(expr: str | None) -> str | None:
    """Show defaults that are structure (functions, flags, enum-like words); hide anything that looks like data."""
    if expr is None:
        return None
    e = re.sub(r"::\s*[\w.\"]+(?:\s+(?:varying|precision|with(?:out)?\s+time\s+zone))?(?:\([^)]*\))?(?:\[\])*", "", expr).strip()
    e = re.sub(r"\s+", " ", e)
    while e.startswith("(") and e.endswith(")") and inner(e).count("(") == inner(e).count(")"):
        e = inner(e).strip()
    low = e.lower()
    if re.fullmatch(r"nextval\(.*\)", low):
        return "nextval(sequence)"
    if low in _SAFE_KEYWORDS:
        return low
    if re.fullmatch(r"-?\d+(\.\d+)?", e):
        return e if len(re.sub(r"\D", "", e)) <= 6 else "(number)"
    if re.fullmatch(r"'[^']*'", e):
        s = e[1:-1]
        if s in ("", "{}", "[]") or (_SAFE_WORD.fullmatch(s) and not re.search(r"\d{4,}|@", s)):
            return e
        return "(literal)"
    if re.fullmatch(r"(?i)array\[\s*\]", e):
        return "ARRAY[]"
    if re.fullmatch(r"[\w.]+\(.*\)", e) and len(e) <= 60:
        lits = re.findall(r"'([^']*)'", e)
        if all(_SAFE_WORD.fullmatch(x) and not re.search(r"\d{4,}|@", x) for x in lits) and not re.search(r"\d{7,}", e):
            return e
    return "(expression)"


# --------------------------------------------------------------- columns ---
COL_STOP = {"not", "null", "default", "primary", "unique", "references", "check", "constraint", "generated",
            "collate", "deferrable", "initially"}
REF_ACTIONS = {"cascade", "restrict", "no", "action", "set", "null", "default"}


def join_type(toks: list[str]) -> str:
    out = ""
    for t in toks:
        if out and not t.startswith(("(", "[", "::")):
            out += " "
        out += t
    return norm_type(out)


def norm_type(t: str) -> str:
    t = re.sub(r"\s+", " ", t.strip())
    t = re.sub(r'(?i)\bpublic\.', "", t).replace('"', "")
    return t


def parse_refs(toks: list[str], i: int) -> tuple[tuple[str, str | None], int]:
    """toks[i] is the word after REFERENCES. Returns ((table, column), next index)."""
    target = norm_name(toks[i])
    i += 1
    col = None
    if i < len(toks) and toks[i].startswith("("):
        cols = col_list(toks[i])
        col = cols[0] if cols else None
        i += 1
    while i < len(toks):
        w = toks[i].lower()
        if w == "on" and i + 1 < len(toks) and toks[i + 1].lower() in ("delete", "update"):
            i += 2
            while i < len(toks) and toks[i].lower() in REF_ACTIONS:
                i += 1
                if toks[i - 1].lower() == "set" and i < len(toks) and toks[i].startswith("("):
                    i += 1
            continue
        if w == "match":
            i += 2
            continue
        if w in ("deferrable", "initially", "deferred", "immediate") or (w == "not" and i + 1 < len(toks) and toks[i + 1].lower() == "deferrable"):
            i += 1
            continue
        break
    return (target, col), i


def parse_column(defn: str, table: str) -> Column | None:
    toks = tokens(defn)
    if not toks:
        return None
    col = Column(norm_name(toks[0]))
    i, typ = 1, []
    while i < len(toks) and toks[i].lower() not in COL_STOP:
        typ.append(toks[i])
        i += 1
    col.type = join_type(typ)
    cname = None
    while i < len(toks):
        w = toks[i].lower()
        if w == "constraint":
            cname = norm_name(toks[i + 1]) if i + 1 < len(toks) else None
            i += 2
        elif w == "not" and i + 1 < len(toks) and toks[i + 1].lower() == "null":
            col.nullable = False
            i += 2
        elif w == "null":
            col.nullable = True
            i += 1
        elif w == "default":
            j = i + 1
            while j < len(toks) and toks[j].lower() not in COL_STOP:
                j += 1
            col.default = join_type(toks[i + 1:j]) or None
            i = j
        elif w == "primary":
            col.pk, col.nullable = True, False
            i += 2
        elif w == "unique":
            col.unique = True
            i += 1
            while i < len(toks) and toks[i].lower() in ("nulls", "not", "distinct"):
                i += 1
        elif w == "references":
            col.fk, i = parse_refs(toks, i + 1)
            col.fk_name = cname or f"{table.split('.')[-1]}_{col.name}_fkey"
        elif w == "check":
            i += 2
            if i < len(toks) and toks[i].lower() == "no" and i + 1 < len(toks) and toks[i + 1].lower() == "inherit":
                i += 2
        elif w == "generated":
            j = i + 1
            while j < len(toks) and toks[j].lower() not in ("as",):
                j += 1
            nxt = toks[j + 1].lower() if j + 1 < len(toks) else ""
            col.default = "identity" if nxt == "identity" else "generated"
            i = j + 2
            while i < len(toks) and (toks[i].startswith("(") or toks[i].lower() == "stored"):
                i += 1
        elif w == "collate":
            i += 2
        else:
            i += 1
    return col


# ------------------------------------------------------------ statements ---
def table_constraint(s: Schema, t: Table, defn: str) -> bool:
    """Apply a table-level constraint. Returns False if defn is not a constraint."""
    toks = tokens(defn)
    if not toks:
        return True
    cname = None
    if toks[0].lower() == "constraint":
        cname = norm_name(toks[1])
        toks = toks[2:]
    if not toks:
        return True
    w = toks[0].lower()
    short = t.name.split(".")[-1]
    if w == "primary":
        if len(toks) > 3 and toks[2].lower() == "using" and toks[3].lower() == "index":
            idx = s.indexes.get(norm_name(toks[4])) if len(toks) > 4 else None
            cols = idx["cols_list"] if idx else []
        else:
            cols = col_list(toks[2]) if len(toks) > 2 else []
        for c in cols:
            if c in t.columns:
                t.columns[c].pk, t.columns[c].nullable = True, False
        t.pk_name = cname or f"{short}_pkey"
        return True
    if w == "foreign":
        cols = col_list(toks[2]) if len(toks) > 2 else []
        if len(toks) > 4 and toks[3].lower() == "references":
            (target, _), _ = parse_refs(toks, 4)
            tcols = col_list(toks[5]) if len(toks) > 5 and toks[5].startswith("(") else [None] * len(cols)
            for k, c in enumerate(cols):
                if c in t.columns:
                    t.columns[c].fk = (target, tcols[k] if k < len(tcols) else None)
                    t.columns[c].fk_name = cname or f"{short}_{c}_fkey"
        return True
    if w == "unique":
        j = 1
        while j < len(toks) and not toks[j].startswith("("):
            j += 1
        cols = col_list(toks[j]) if j < len(toks) else []
        if len(toks) > 2 and toks[1].lower() == "using" and toks[2].lower() == "index":
            idx = s.indexes.get(norm_name(toks[3])) if len(toks) > 3 else None
            cols = idx["cols_list"] if idx else []
        name = cname or f"{short}_{'_'.join(cols)}_key"
        if len(cols) == 1 and cols[0] in t.columns:
            t.columns[cols[0]].unique = True
        t.uniques[name] = cols
        return True
    return w in ("check", "exclude")


def create_table(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^CREATE\s+(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})\s*(.*)$", stmt)
    if not m:
        s.unparsed += 1
        return
    name, rest = norm_name(m.group(1)), m.group(2).strip()
    if re.match(r"(?is)^PARTITION\s+OF\b", rest):
        return                                           # partitions share the parent's columns
    if name in s.tables and not s.tables[name].external and re.search(r"(?i)\bIF\s+NOT\s+EXISTS\b", stmt[:80]):
        return
    t = s.tables.get(name)
    if t is None or not t.external:
        t = Table(name)
    t.external = False
    s.tables[name] = t
    if not rest.startswith("("):
        return                                           # CREATE TABLE ... AS: columns unknown
    toks = tokens(rest)
    for defn in split_top(inner(toks[0])):
        first = defn.split(None, 1)[0].lower() if defn.split() else ""
        if first == "like":
            src = s.tables.get(norm_name(defn.split()[1]))
            if src:
                for c in src.columns.values():
                    t.columns[c.name] = Column(c.name, c.type, c.nullable, None)
            continue
        if first in ("constraint", "primary", "foreign", "unique", "check", "exclude"):
            table_constraint(s, t, defn)
            continue
        col = parse_column(defn, name)
        if col:
            t.columns[col.name] = col
            if col.pk:
                t.pk_name = t.pk_name or f"{name.split('.')[-1]}_pkey"
            if col.unique:
                t.uniques[f"{name.split('.')[-1]}_{col.name}_key"] = [col.name]


def drop_constraint(t: Table, cname: str) -> None:
    if t.pk_name == cname:
        for c in t.columns.values():
            c.pk = False
        t.pk_name = None
    for c in t.columns.values():
        if c.fk_name == cname:
            c.fk, c.fk_name = None, None
    cols = t.uniques.pop(cname, None)
    if cols and len(cols) == 1 and cols[0] in t.columns:
        t.columns[cols[0]].unique = any(v == cols for v in t.uniques.values())


def rename_table(s: Schema, old: str, new: str) -> None:
    t = s.tables.pop(old, None)
    if not t:
        return
    t.name = new
    s.tables[new] = t
    for other in s.tables.values():
        for c in other.columns.values():
            if c.fk and c.fk[0] == old:
                c.fk = (new, c.fk[1])
    for idx in s.indexes.values():
        if idx["table"] == old:
            idx["table"] = new


def drop_table(s: Schema, name: str) -> None:
    s.tables.pop(name, None)
    for other in s.tables.values():
        for c in other.columns.values():
            if c.fk and c.fk[0] == name:
                c.fk, c.fk_name = None, None
    for k in [k for k, v in s.indexes.items() if v["table"] == name]:
        del s.indexes[k]


def alter_table(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s*\*?\s+(.*)$", stmt)
    if not m:
        s.unparsed += 1
        return
    name, rest = norm_name(m.group(1)), m.group(2).strip()
    rm = re.match(rf"(?is)^RENAME\s+TO\s+({QNAME})$", rest)
    if rm:
        new = norm_name(rm.group(1))
        if "." in name and "." not in new:
            new = name.rsplit(".", 1)[0] + "." + new
        rename_table(s, name, new)
        return
    t = s.table(name)
    for action in split_top(rest):
        a = action.strip()
        low = re.sub(r"\s+", " ", a.lower())
        if low.startswith(("enable row level security", "force row level security")):
            t.rls = True
        elif low.startswith("disable row level security"):
            t.rls = False
        elif re.match(r"add (constraint|primary key|foreign key|unique|check|exclude)\b", low):
            table_constraint(s, t, a[3:].strip())
        elif low.startswith("add "):
            d = re.sub(r"(?is)^ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?", "", a)
            col = parse_column(d, name)
            if col and (col.name not in t.columns or not re.search(r"(?i)if\s+not\s+exists", a[:40])):
                t.columns[col.name] = col
                if col.unique:
                    t.uniques[f"{name.split('.')[-1]}_{col.name}_key"] = [col.name]
                if col.pk:
                    t.pk_name = t.pk_name or f"{name.split('.')[-1]}_pkey"
        elif low.startswith("drop constraint"):
            cm = re.match(rf"(?is)^DROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?({IDENT})", a)
            if cm:
                drop_constraint(t, norm_name(cm.group(1)))
        elif low.startswith("drop "):
            cm = re.match(rf"(?is)^DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?({IDENT})", a)
            if cm:
                cname = norm_name(cm.group(1))
                t.columns.pop(cname, None)
                for k in [k for k, v in t.uniques.items() if cname in v]:
                    del t.uniques[k]
                for k in [k for k, v in s.indexes.items() if v["table"] == name and cname in v["cols_list"]]:
                    del s.indexes[k]
                for other in s.tables.values():
                    for c in other.columns.values():
                        if c.fk == (name, cname):
                            c.fk, c.fk_name = None, None
        elif low.startswith("rename constraint"):
            continue
        elif low.startswith("rename "):
            cm = re.match(rf"(?is)^RENAME\s+(?:COLUMN\s+)?({IDENT})\s+TO\s+({IDENT})", a)
            if cm:
                old, new = norm_name(cm.group(1)), norm_name(cm.group(2))
                if old in t.columns and new not in t.columns:
                    t.columns[old].name = new
                    t.columns = {(new if k == old else k): v for k, v in t.columns.items()}
                for other in s.tables.values():
                    for c in other.columns.values():
                        if c.fk == (name, old):
                            c.fk = (name, new)
                for v in list(t.uniques.values()) + [i["cols_list"] for i in s.indexes.values() if i["table"] == name]:
                    v[:] = [new if x == old else x for x in v]
        elif low.startswith("alter "):
            cm = re.match(rf"(?is)^ALTER\s+(?:COLUMN\s+)?({IDENT})\s+(.*)$", a)
            if not cm:
                continue
            col = t.columns.get(norm_name(cm.group(1)))
            if col is None:
                if not t.external:
                    continue
                col = t.columns[norm_name(cm.group(1))] = Column(norm_name(cm.group(1)))
            op = cm.group(2).strip()
            opl = re.sub(r"\s+", " ", op.lower())
            if opl.startswith(("type ", "set data type ")):
                ty = re.sub(r"(?is)^(SET\s+DATA\s+)?TYPE\s+", "", op)
                ty = re.split(r"(?i)\s+USING\s+|\s+COLLATE\s+", ty)[0]
                col.type = norm_type(ty)
            elif opl.startswith("set default"):
                col.default = op[len("set default"):].strip()
            elif opl.startswith("drop default"):
                col.default = None
            elif opl.startswith("set not null"):
                col.nullable = False
            elif opl.startswith("drop not null"):
                col.nullable = True
            elif opl.startswith("add generated"):
                col.default = "identity"
            elif opl.startswith("drop identity"):
                col.default = None


def create_type(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^CREATE\s+TYPE\s+({QNAME})\s+AS\s+ENUM\s*(\(.*\))", stmt)
    if m:
        s.enums[norm_name(m.group(1))] = [sql_literal(x.strip()) for x in split_top(inner(m.group(2))) if x.strip()]


def alter_type(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^ALTER\s+TYPE\s+({QNAME})\s+(.*)$", stmt)
    if not m:
        return
    name, rest = norm_name(m.group(1)), m.group(2).strip()
    vals = s.enums.setdefault(name, [])
    am = re.match(r"(?is)^ADD\s+VALUE\s+(?:IF\s+NOT\s+EXISTS\s+)?('(?:[^']|'')*')(?:\s+(BEFORE|AFTER)\s+('(?:[^']|'')*'))?", rest)
    if am:
        v = sql_literal(am.group(1))
        if v in vals:
            return
        if am.group(2) and sql_literal(am.group(3)) in vals:
            k = vals.index(sql_literal(am.group(3)))
            vals.insert(k if am.group(2).upper() == "BEFORE" else k + 1, v)
        else:
            vals.append(v)
        return
    rm = re.match(r"(?is)^RENAME\s+VALUE\s+('(?:[^']|'')*')\s+TO\s+('(?:[^']|'')*')", rest)
    if rm:
        old, new = sql_literal(rm.group(1)), sql_literal(rm.group(2))
        s.enums[name] = [new if x == old else x for x in vals]
        return
    tm = re.match(rf"(?is)^RENAME\s+TO\s+({QNAME})", rest)
    if tm:
        s.enums[norm_name(tm.group(1))] = s.enums.pop(name)


def create_index(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?({IDENT}\s+)?ON\s+(?:ONLY\s+)?({QNAME})\s*(?:USING\s+(\w+)\s*)?(\(.*)$", stmt)
    if not m:
        s.unparsed += 1
        return
    table = norm_name(m.group(3))
    toks = tokens(m.group(5))
    cols = [re.sub(r"(?i)\s+(asc|desc|nulls\s+(first|last))\b.*$", "", x).strip() for x in split_top(inner(toks[0]))]
    cols_list = [norm_name(c) if re.fullmatch(IDENT, c) else c for c in cols]
    name = norm_name(m.group(2)) if m.group(2) else f"{table.split('.')[-1]}_{'_'.join(cols_list)}_idx"
    s.indexes[name] = {"table": table, "unique": bool(m.group(1)), "cols_list": cols_list,
                       "partial": bool(re.search(r"(?i)\bWHERE\b", m.group(5)[len(toks[0]):])), "method": (m.group(4) or "").lower()}


def create_view(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:RECURSIVE\s+)?(MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", stmt)
    if m:
        s.views[norm_name(m.group(2))] = bool(m.group(1))


def create_function(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^CREATE\s+(?:OR\s+REPLACE\s+)?(FUNCTION|PROCEDURE)\s+({QNAME})\s*(\(.*)$", stmt)
    if not m:
        s.unparsed += 1
        return
    name = norm_name(m.group(2))
    toks = tokens(m.group(3))
    args = sig(toks[0])
    after = " ".join(t for t in toks[1:] if not t.startswith("$"))
    rm = re.search(r"(?is)\bRETURNS\s+(SETOF\s+)?(TABLE|TRIGGER|event_trigger|[\w.\"]+)", after)
    returns = (rm.group(2).lower() if rm else ("procedure" if m.group(1).upper() == "PROCEDURE" else ""))
    f = s.functions.setdefault(name, {"sigs": {}})
    f["sigs"][args] = {"returns": returns, "definer": bool(re.search(r"(?i)\bSECURITY\s+DEFINER\b", after))}


def sig(group: str) -> str:
    """Argument types only, so overloads are told apart and DROP FUNCTION f(type) can match."""
    out = []
    for a in split_top(inner(group)):
        a = re.split(r"(?i)\s+DEFAULT\s+|\s*=\s*", a)[0].strip()
        words = a.split()
        if words and words[0].lower() in ("in", "out", "inout", "variadic"):
            words = words[1:]
        if len(words) >= 2 and not re.match(r"(?i)^(character|double|timestamp|time|bit)$", words[0]):
            words = words[1:]
        if words:
            out.append(norm_type(" ".join(words)).lower())
    return ",".join(out)


def drop_stmt(s: Schema, stmt: str) -> None:
    m = re.match(r"(?is)^DROP\s+(TABLE|(?:MATERIALIZED\s+)?VIEW|INDEX|TYPE|FUNCTION|PROCEDURE)\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(.*?)(?:\s+(?:CASCADE|RESTRICT))?$", stmt)
    if not m:
        return
    kind = m.group(1).upper().split()[-1]
    for item in split_top(m.group(2)):
        if kind in ("FUNCTION", "PROCEDURE"):
            fm = re.match(rf"(?s)^({QNAME})\s*(\(.*\))?$", item.strip())
            if not fm:
                continue
            fname = norm_name(fm.group(1))
            f = s.functions.get(fname)
            if f is None:
                continue
            if fm.group(2):
                f["sigs"].pop(sig(fm.group(2)), None)
            if not fm.group(2) or not f["sigs"]:
                del s.functions[fname]
            continue
        name = norm_name(item)
        if kind == "TABLE":
            drop_table(s, name)
        elif kind == "VIEW":
            s.views.pop(name, None)
        elif kind == "INDEX":
            s.indexes.pop(name, None)
        elif kind == "TYPE":
            s.enums.pop(name, None)


def comment_on(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^COMMENT\s+ON\s+(TABLE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|PROCEDURE|TYPE)\s+({QNAME})\s*(?:\([^)]*\))?\s+IS\s+('(?:[^']|'')*')$", stmt)
    if not m:
        return
    kind = m.group(1).upper().split()[-1]
    key = {"TABLE": "tables", "VIEW": "views", "FUNCTION": "functions", "PROCEDURE": "functions", "TYPE": "enums"}[kind]
    s.comments[key][norm_name(m.group(2))] = re.sub(r"\s+", " ", sql_literal(m.group(3))).strip()


def rename_other(s: Schema, stmt: str) -> None:
    m = re.match(rf"(?is)^ALTER\s+(INDEX|(?:MATERIALIZED\s+)?VIEW|FUNCTION|PROCEDURE)\s+(?:IF\s+EXISTS\s+)?({QNAME})\s*(\([^)]*\))?\s+RENAME\s+TO\s+({IDENT})$", stmt)
    if not m:
        return
    kind, old = m.group(1).upper().split()[-1], norm_name(m.group(2))
    new = norm_name(m.group(4))
    if "." in old:
        new = old.rsplit(".", 1)[0] + "." + new
    store = {"INDEX": s.indexes, "VIEW": s.views, "FUNCTION": s.functions, "PROCEDURE": s.functions}[kind]
    if old in store:
        store[new] = store.pop(old)


DO_INNER = re.compile(r"(?is)\b(ALTER\s+TABLE|CREATE\s+(?:UNIQUE\s+)?INDEX|CREATE\s+TYPE|ALTER\s+TYPE|CREATE\s+TABLE|DROP\s+TABLE|DROP\s+INDEX)\b")


def apply_statement(s: Schema, stmt: str, lead: str = "") -> None:
    head = re.sub(r"\s+", " ", stmt[:160]).upper()
    if head.startswith(("INSERT", "COPY", "UPDATE ", "DELETE ", "MERGE ", "TRUNCATE")):
        s.skipped_data += 1
        return
    if head.startswith("DO ") or head.startswith("DO$"):
        body = re.search(r"(\$(?:[A-Za-z_]\w*)?\$)(.*)\1", stmt, re.S)
        if body:                                         # idempotent DDL wrapped in DO blocks (not EXECUTE strings)
            for piece, _ in split_statements(body.group(2)):
                mm = DO_INNER.search(piece)
                pre = piece[:mm.start()] if mm else ""
                if mm and not re.search(r"(?i)\bEXECUTE\b", pre) and pre.count("'") % 2 == 0:
                    apply_statement(s, piece[mm.start():].strip())
        return
    if re.match(r"CREATE (GLOBAL |LOCAL )?(TEMP |TEMPORARY |UNLOGGED )?TABLE ", head):
        create_table(s, stmt)
        if lead and stmt:
            m = re.match(rf"(?is)^CREATE\s+.*?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", stmt)
            if m and len(lead) <= 200:
                s.comments["tables"].setdefault(norm_name(m.group(1)), lead)
    elif head.startswith("ALTER TABLE "):
        alter_table(s, stmt)
    elif re.match(r"CREATE TYPE \S+ AS ENUM", head):
        create_type(s, stmt)
    elif head.startswith("ALTER TYPE "):
        alter_type(s, stmt)
    elif re.match(r"CREATE (UNIQUE )?INDEX", head):
        create_index(s, stmt)
    elif re.match(r"CREATE (OR REPLACE )?(TEMP |TEMPORARY )?(RECURSIVE )?(MATERIALIZED )?VIEW", head):
        create_view(s, stmt)
    elif re.match(r"CREATE (OR REPLACE )?(FUNCTION|PROCEDURE) ", head):
        create_function(s, stmt)
    elif head.startswith("DROP "):
        drop_stmt(s, stmt)
    elif head.startswith("COMMENT ON "):
        comment_on(s, stmt)
    elif re.match(r"ALTER (INDEX|VIEW|MATERIALIZED VIEW|FUNCTION|PROCEDURE) ", head):
        rename_other(s, stmt)


def parse_sql(texts: list[str]) -> Schema:
    s = Schema()
    for text in texts:
        for stmt, lead in split_statements(text):
            apply_statement(s, stmt, lead)
    return s


# ---------------------------------------------------------------- prisma ---


def parse_prisma(text: str) -> Schema:
    s = Schema()
    text = re.sub(r"//[^\n]*", "", text)
    blocks = re.findall(r"(?s)\b(model|enum|view)\s+(\w+)\s*\{(.*?)\n\}", text)
    models = {name: body for kind, name, body in blocks if kind in ("model", "view")}
    table_of = {}
    for name, body in models.items():
        mm = re.search(r'@@map\(\s*(?:name:\s*)?"([^"]+)"', body)
        table_of[name] = mm.group(1) if mm else name
    for kind, name, body in blocks:
        if kind == "enum":
            vals = []
            for line in body.splitlines():
                line = line.strip()
                if line and not line.startswith("@@"):
                    vals.append(line.split()[0])
            mm = re.search(r'@@map\(\s*"([^"]+)"', body)
            s.enums[mm.group(1) if mm else name] = vals
            continue
        tname = table_of[name]
        if kind == "view":
            s.views[tname] = False
            continue
        t = s.tables[tname] = Table(tname)
        pending_fk, f2c = [], {}
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("@@"):
                am = re.match(r"@@(id|unique|index)\(\s*(?:fields:\s*)?\[([^\]]*)\](.*)\)", line)
                if am:
                    cols = [c.strip().split("(")[0] for c in am.group(2).split(",") if c.strip()]
                    if am.group(1) == "id":
                        for c in cols:
                            pending_fk.append(("pk", c))
                        t.pk_name = f"{tname}_pkey"
                    elif am.group(1) == "unique":
                        t.uniques[f"{tname}_{'_'.join(cols)}_key"] = cols
                    else:
                        nm = re.search(r'name:\s*"([^"]+)"|map:\s*"([^"]+)"', am.group(3))
                        iname = (nm.group(1) or nm.group(2)) if nm else f"{tname}_{'_'.join(cols)}_idx"
                        s.indexes[iname] = {"table": tname, "unique": False, "cols_list": cols, "partial": False, "method": ""}
                continue
            fm = re.match(r"(\w+)\s+(\w+)(\[\])?(\?)?\s*(.*)$", line)
            if not fm:
                continue
            fname, ftype, is_list, opt, attrs = fm.groups()
            if ftype in models:                           # relation field: virtual, gives the FK
                rm = re.search(r"@relation\(([^)]*)\)", attrs)
                if rm:
                    fields = re.search(r"fields:\s*\[([^\]]*)\]", rm.group(1))
                    refs = re.search(r"references:\s*\[([^\]]*)\]", rm.group(1))
                    if fields:
                        fl = [x.strip() for x in fields.group(1).split(",")]
                        rl = [x.strip() for x in refs.group(1).split(",")] if refs else [None] * len(fl)
                        for k, f in enumerate(fl):
                            pending_fk.append(("fk", f, table_of[ftype], rl[k] if k < len(rl) else None, ftype))
                continue
            cm = re.search(r'@map\(\s*"([^"]+)"', attrs)
            col = Column(cm.group(1) if cm else fname)
            db = re.search(r"@db\.(\w+(?:\([^)]*\))?)", attrs)
            col.type = ftype + ("[]" if is_list else "") + (f" ({db.group(1)})" if db else "")
            col.nullable = bool(opt)
            dm = re.search(r"@default\(((?:[^()]|\([^()]*\))*)\)", attrs)
            if dm:
                col.default = dm.group(1).strip()
            if re.search(r"@id\b", attrs):
                col.pk, col.nullable = True, False
                t.pk_name = f"{tname}_pkey"
            if re.search(r"@unique\b", attrs):
                col.unique = True
            t.columns[col.name] = col
            f2c[fname] = col.name
        for p in pending_fk:
            if p[0] == "pk":
                c = t.columns.get(f2c.get(p[1], p[1]))
                if c:
                    c.pk, c.nullable = True, False
            else:
                c = t.columns.get(f2c.get(p[1], p[1]))
                if c:
                    target_body = models.get(p[4], "")
                    ref_col = p[3]
                    rmap = re.search(rf"^\s*{ref_col}\s+\w+.*@map\(\s*\"([^\"]+)\"", target_body, re.M) if ref_col else None
                    c.fk = (p[2], rmap.group(1) if rmap else ref_col)
                    c.fk_name = f"{tname}_{c.name}_fkey"
    return s


# ---------------------------------------------------------------- inputs ---
def collect_inputs(sources: list[str], kind: str) -> tuple[list[Path], list[str]]:
    files, seeds = [], []
    for src in sources:
        p = Path(src).expanduser()
        if not p.exists():
            raise SystemExit(f"db-map: source not found: {src}")
        if p.is_dir():
            pattern = "*.prisma" if kind == "prisma" else "*.sql"
            cand = sorted(x for x in p.glob(pattern) if x.is_file())
        else:
            cand = [p]
        for f in cand:
            if "seed" in f.name.lower():
                seeds.append(f.name)
                continue
            files.append(f)
    if not files:
        raise SystemExit("db-map: no schema files found in the sources")
    return files, seeds


def source_label(src: str) -> str:
    p = Path(src).expanduser().resolve()
    base = p if p.is_dir() else p.parent
    r = subprocess.run(["git", "-C", str(base), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        top = Path(r.stdout.strip()).resolve()
        rel = p.relative_to(top).as_posix() if p != top else "."
        return f"{top.name}:{rel}"
    return f"{p.parent.name}:{p.name}"


# ---------------------------------------------------------------- render ---
def esc(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def mermaid_id(name: str) -> str:
    return re.sub(r"\W", "_", name)


def fk_edges(s: Schema) -> list[tuple[str, str, str]]:
    edges = {}
    for t in s.tables.values():
        for c in t.columns.values():
            if c.fk:
                edges.setdefault((t.name, c.fk[0]), c.name)
    return [(a, b, col) for (a, b), col in edges.items()]


def main_edges(s: Schema) -> list[tuple[str, str, str]]:
    edges = fk_edges(s)
    deg: dict[str, int] = {}
    for a, b, _ in edges:
        deg[a] = deg.get(a, 0) + 1
        deg[b] = deg.get(b, 0) + 1
    edges.sort(key=lambda e: (-(min(deg[e[0]], deg[e[1]])), -(deg[e[0]] + deg[e[1]]), e[0], e[1]))
    return sorted(edges[:MAX_EDGES])


def render(s: Schema, args, notes: dict, label: str | list[str], sha: str) -> str:
    tnotes = (notes or {}).get("tables") or {}
    fnotes = (notes or {}).get("functions") or {}
    vnotes = (notes or {}).get("views") or {}
    enotes = (notes or {}).get("enums") or {}
    inotes = (notes or {}).get("indexes") or {}
    pid = f"{args.prefix}-DB-MAP" + (f"-{args.id_suffix}" if args.id_suffix else "")
    title = args.title or f"{args.project} database map"
    meta = {
        "id": pid, "title": title, "project": args.project, "lane": "development", "doc_type": "system",
        "areas": [a for a in (args.areas or "").split(",") if a], "access": "team", "owner": "lead-dev",
        "status": "canonical", "last_reviewed": None, "review_every_days": 30, "source": label,
        "source_sha": sha, "ingest": True,
    }
    tables = [t for t in sorted(s.tables.values(), key=lambda x: x.name) if not t.external]
    external = [t for t in sorted(s.tables.values(), key=lambda x: x.name) if t.external]
    edges = fk_edges(s)
    rls_on = sum(1 for t in tables if t.rls)
    src_txt = ", ".join(label) if isinstance(label, list) else label
    L = [f"# {title}", "",
         f"The shape of the {args.project} database: {len(tables)} tables, {len(s.enums)} enums, {len(s.views)} views, "
         f"{len(s.functions)} functions, {len(edges)} foreign-key links; RLS on for {rls_on} of {len(tables)} tables.",
         f"GENERATED by brain-tools db-map.py from the schema only ({src_txt}); it holds no rows of data, no keys and no policy SQL.",
         "Do not edit by hand: purposes come from db-map.notes.yaml, everything else from the migrations.", ""]
    L += ["## Main links", "", f"The {min(len(edges), MAX_EDGES)} foreign-key links between the most connected tables"
          + (f" (of {len(edges)})." if len(edges) > MAX_EDGES else "."), "", "```mermaid", "erDiagram"]
    for a, b, col in main_edges(s):
        L.append(f'    {mermaid_id(a)} }}o--|| {mermaid_id(b)} : "{col}"')
    L += ["```", ""]
    if s.enums:
        L += ["## Enums", "", "| Enum | Values | Purpose |", "|---|---|---|"]
        for name in sorted(s.enums):
            L.append(f"| {esc(name)} | {esc(', '.join(s.enums[name]))} | {esc(enotes.get(name) or '')} |")
        L.append("")
    refs: dict[str, list[str]] = {}
    for a, b, col in sorted((t.name, c.fk[0], c.name) for t in s.tables.values() for c in t.columns.values() if c.fk):
        refs.setdefault(b, []).append(f"{a}.{col}")
    idx_by_table: dict[str, list[str]] = {}
    for iname in sorted(s.indexes):
        i = s.indexes[iname]
        bits = ", ".join(i["cols_list"])
        tag = " unique" if i["unique"] else ""
        tag += " partial" if i["partial"] else ""
        tag += f" {i['method']}" if i["method"] and i["method"] != "btree" else ""
        purpose = f": {inotes[iname]}" if inotes.get(iname) else ""
        idx_by_table.setdefault(i["table"], []).append(f"{iname} ({bits}){tag}{purpose}")
    for t in tables:
        L += [f"## {t.name}", "", f"Purpose: {tnotes.get(t.name) or 'to be written'} · RLS: {'on' if t.rls else 'off'}", ""]
        if t.columns:
            L += ["| Column | Type | Null | Default | Key |", "|---|---|---|---|---|"]
            for c in t.columns.values():
                key = []
                if c.pk:
                    key.append("PK")
                if c.unique and not c.pk:
                    key.append("unique")
                if c.fk:
                    key.append(f"FK → {c.fk[0]}" + (f".{c.fk[1]}" if c.fk[1] else ""))
                L.append(f"| {esc(c.name)} | {esc(c.type)} | {'yes' if c.nullable else 'no'} | "
                         f"{esc(safe_default(c.default) or '')} | {esc(', '.join(key))} |")
            L.append("")
        multi = [f"({', '.join(v)})" for v in t.uniques.values() if len(v) > 1]
        if multi:
            L += [f"Unique together: {', '.join(sorted(set(multi)))}", ""]
        if idx_by_table.get(t.name):
            L += [f"Indexes: {'; '.join(idx_by_table[t.name])}", ""]
        if refs.get(t.name):
            L += [f"Referenced by: {', '.join(refs[t.name])}", ""]
    if external:
        L += ["## Changed here, created elsewhere", "",
              "Tables these sources alter but do not create (their shape is in another source):", ""]
        for t in external:
            cols = ", ".join(f"{c.name} {c.type}".strip() for c in t.columns.values())
            L.append(f"- {t.name}: RLS {'on' if t.rls else 'off'}" + (f"; columns touched: {esc(cols)}" if cols else ""))
        L.append("")
    if s.views:
        L += ["## Views", "", "| View | Kind | Purpose |", "|---|---|---|"]
        for v in sorted(s.views):
            L.append(f"| {esc(v)} | {'materialized' if s.views[v] else 'view'} | {esc(vnotes.get(v) or '')} |")
        L.append("")
    if s.functions:
        L += ["## Functions", "", "| Function | Returns | Security definer | Purpose |", "|---|---|---|---|"]
        for fname in sorted(s.functions):
            f = s.functions[fname]
            over = f" ({len(f['sigs'])} versions)" if len(f["sigs"]) > 1 else ""
            returns = ", ".join(sorted({v["returns"] for v in f["sigs"].values() if v["returns"]}))
            definer = any(v["definer"] for v in f["sigs"].values())
            L.append(f"| {esc(fname)}{over} | {esc(returns)} | {'yes' if definer else ''} | {esc(fnotes.get(fname) or '')} |")
        L.append("")
    return join_frontmatter(meta, "\n".join(L).rstrip() + "\n")


KEEP_IN_MAIN = ("Main links", "Enums")


def split_pages(page: str, out: Path, max_bytes: int) -> dict[Path, str]:
    """One page if it fits; else the main page keeps the overview (Main links, Enums) and a Parts list, and the
    other sections (tables, views, functions) go in order into <stem>-2.md, -3.md ..., each under max_bytes."""
    if len(page.encode()) <= max_bytes:
        return {out: page}
    meta, body = split_frontmatter(page)
    chunks = body.split("\n## ")
    head, sections = chunks[0], ["## " + c for c in chunks[1:]]
    main = [x for x in sections if x[3:].split("\n", 1)[0].strip() in KEEP_IN_MAIN]
    rest = [x for x in sections if x not in main]
    budget = max_bytes - 2000
    parts: list[list[str]] = [[]]
    for sec in rest:
        if len(sec.encode()) > budget:
            raise SystemExit(f"db-map: section '{sec.splitlines()[0]}' alone is over {budget} bytes; cannot split it")
        if parts[-1] and sum(len(x.encode()) for x in parts[-1]) + len(sec.encode()) > budget:
            parts.append([])
        parts[-1].append(sec)
    pages: dict[Path, str] = {}
    listing = ["## Parts", "", "The rest of the map is split into parts (each page stays under the size cap):", ""]
    for n, secs in enumerate(parts, start=2):
        first, last = secs[0].splitlines()[0][3:], secs[-1].splitlines()[0][3:]
        path = out.with_name(f"{out.stem}-{n}{out.suffix}")
        listing.append(f"- [{first} … {last}]({path.name})")
        pm = dict(meta)
        pm["id"] = f"{meta['id']}-P{n}"
        pm["title"] = f"{meta['title']} (part {n}: {first} … {last})"
        text = (f"# {pm['title']}\n\nPart {n} of the generated map; the overview is [{out.name}]({out.name}).\n\n"
                + "\n".join(s.rstrip() + "\n" for s in secs))
        pages[path] = join_frontmatter(pm, text)
    main_text = head.rstrip() + "\n\n" + "\n".join(s.rstrip() + "\n" for s in main) + "\n" + "\n".join(listing) + "\n"
    pages[out] = join_frontmatter(meta, main_text)
    return pages


def merge_notes(path: Path, s: Schema) -> int:
    """Add names that have no entry yet. Never changes or removes a purpose a person wrote. Returns names added."""
    notes = load_yaml(path) or {}
    groups = {"tables": [t.name for t in s.tables.values() if not t.external], "views": list(s.views),
              "functions": list(s.functions), "enums": list(s.enums)}
    added = 0
    out = {}
    for g, names in groups.items():
        cur = dict(notes.get(g) or {})
        for n in sorted(names):
            if n not in cur:
                text = re.sub(r"^[\s=#*-]+|[\s=#*-]+$", "", s.comments[g].get(n, ""))
                if len(text) < 12 or scan_text(text):
                    text = ""
                cur[n] = text
                added += 1
        out[g] = {k: ("" if v is None else v) for k, v in sorted(cur.items())}
    for g, v in notes.items():
        if g not in out:
            out[g] = v
    head = "# db-map.notes.yaml: one-line purposes, written by people. db-map.py merges them into db-map.md.\n" \
           "# Regeneration never changes a purpose here; new names are added with an empty purpose.\n"
    path.write_text(head + yaml_dump(out), encoding="utf-8")
    return added


def source_commit(sources: list[str]) -> str | None:
    """The last commit that touched the source, when it is one path inside a git repo. lint.py compares
    source_sha with exactly this, so a page only shows as drifted when its source really changed."""
    if len(sources) != 1:
        return None
    p = Path(sources[0]).expanduser().resolve()
    cwd = p if p.is_dir() else p.parent
    r = subprocess.run(["git", "-C", str(cwd), "log", "-1", "--format=%H", "--", str(p)],
                       capture_output=True, text=True)
    return r.stdout.strip() or None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--source", action="append", required=True)
    ap.add_argument("--kind", choices=("sql", "dump", "prisma"), default="sql")
    ap.add_argument("--notes")
    ap.add_argument("--out", required=True)
    ap.add_argument("--areas", default="")
    ap.add_argument("--title")
    ap.add_argument("--id-suffix", default="")
    ap.add_argument("--write-notes", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--max-bytes", type=int, default=PAGE_SOFT_CAP, help="split into parts above this size")
    args = ap.parse_args(argv)

    files, seeds = collect_inputs(args.source, args.kind)
    texts = [f.read_text(encoding="utf-8", errors="replace") for f in files]
    sha = source_commit(args.source) or hashlib.sha1("".join(texts).encode("utf-8")).hexdigest()
    if args.kind == "prisma":
        s = Schema()
        for t in texts:
            part = parse_prisma(t)
            s.tables.update(part.tables)
            s.enums.update(part.enums)
            s.views.update(part.views)
            s.indexes.update(part.indexes)
    else:
        s = parse_sql(texts)
    s.seed_files = seeds
    notes_path = Path(args.notes).expanduser() if args.notes else None
    if notes_path and args.write_notes and not args.check:
        added = merge_notes(notes_path, s)
        print(f"notes: {added} new name(s) added to {notes_path}")
    notes = load_yaml(notes_path) if notes_path else {}
    labels = [source_label(x) for x in args.source]
    page = render(s, args, notes or {}, labels[0] if len(labels) == 1 else labels, sha)

    hits = scan_text(page)
    if hits:
        print(f"REFUSED: {len(hits)} secret / personal-data match(es) in the generated page; nothing written.", file=sys.stderr)
        for h in hits[:20]:
            print(f"  {h.kind} {h.name} line {h.line}: {h.excerpt}", file=sys.stderr)
        return 2

    out = Path(args.out).expanduser()
    pages = split_pages(page, out, args.max_bytes)
    total = sum(len(v.encode()) for v in pages.values())
    stats = (f"{sum(1 for t in s.tables.values() if not t.external)} tables, {len(s.enums)} enums, {len(s.views)} views, "
             f"{len(s.functions)} functions, {len(s.indexes)} indexes; {len(files)} file(s); "
             f"{s.skipped_data} data statement(s) skipped; {len(seeds)} seed file(s) ignored; "
             f"{total} bytes in {len(pages)} page(s)")
    stale = sorted(p for p in out.parent.glob(f"{out.stem}-[0-9]*{out.suffix}") if p not in pages)
    changed = [p for p, t in pages.items() if not p.exists() or p.read_text(encoding="utf-8") != t]
    if args.check:
        if changed or stale:
            print(f"db-map: {out} is out of date ({stats})" + (f"; stale parts: {[p.name for p in stale]}" if stale else ""))
            return 1
        print(f"db-map: {out} is up to date")
        return 0
    for p in changed:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(pages[p], encoding="utf-8")
    if stale:
        print(f"db-map: these old parts are no longer generated; remove them by hand: {[str(p) for p in stale]}", file=sys.stderr)
    print(f"db-map: {'wrote ' + ', '.join(p.name for p in sorted(changed)) if changed else 'unchanged'} ({stats})")
    return 0

if __name__ == "__main__":
    sys.exit(main())
