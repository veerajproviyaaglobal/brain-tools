"""A small YAML reader for brain files, standard library only.

Uses PyYAML when it is installed; otherwise parses the subset the brain uses:
mappings, block lists (of scalars or of mappings), inline [a, b] and {a: b},
quoted and plain scalars, null / true / false / numbers, `|` and `>` blocks,
and comments. Dates stay strings, so frontmatter round-trips exactly.
"""
from __future__ import annotations

import re

try:  # pragma: no cover - exercised only where PyYAML exists
    import yaml as _pyyaml
except Exception:  # noqa: BLE001
    _pyyaml = None

__all__ = ["load", "dump", "YamlError"]


class YamlError(ValueError):
    pass


_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?\d+\.\d+$")


def _strip_comment(line: str) -> str:
    out, quote = [], None
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if ch == quote and line[i - 1] != "\\":
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _split_inline(body: str) -> list[str]:
    parts, depth, quote, cur = [], 0, None, []
    for i, ch in enumerate(body):
        if quote:
            cur.append(ch)
            if ch == quote and body[i - 1] != "\\":
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def _split_key(text: str):
    """Return (key, rest) for 'key: rest', or None if text is not a mapping entry."""
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"') and i == 0:
            quote = ch
            continue
        if ch == ":" and (i + 1 == len(text) or text[i + 1] in " \t"):
            key = text[:i].strip()
            if len(key) >= 2 and key[0] == key[-1] and key[0] in "'\"":
                key = key[1:-1]
            return key, text[i + 1:].strip()
    return None


def _scalar(tok: str):
    tok = tok.strip()
    if tok == "":
        return None
    if tok[0] == "[" and tok.endswith("]"):
        return [_scalar(p) for p in _split_inline(tok[1:-1])]
    if tok[0] == "{" and tok.endswith("}"):
        out = {}
        for p in _split_inline(tok[1:-1]):
            kv = _split_key(p)
            if kv is None:
                raise YamlError(f"bad inline mapping entry: {p!r}")
            out[kv[0]] = _scalar(kv[1])
        return out
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        return bytes(tok[1:-1], "utf-8").decode("unicode_escape") if "\\" in tok else tok[1:-1]
    if len(tok) >= 2 and tok[0] == tok[-1] == "'":
        return tok[1:-1].replace("''", "'")
    low = tok.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT.match(tok):
        return int(tok)
    if _FLOAT.match(tok):
        return float(tok)
    return tok


class _Parser:
    def __init__(self, text: str):
        self.lines = []  # (indent, content, raw)
        for raw in text.splitlines():
            if raw.strip() in ("---", "...") and not self.lines:
                continue
            content = _strip_comment(raw)
            if not content.strip():
                self.lines.append((None, "", raw))
                continue
            indent = len(content) - len(content.lstrip(" "))
            self.lines.append((indent, content.strip(), raw))
        self.i = 0

    def _skip_blank(self):
        while self.i < len(self.lines) and self.lines[self.i][0] is None:
            self.i += 1

    def parse(self):
        self._skip_blank()
        if self.i >= len(self.lines):
            return None
        return self._block(self.lines[self.i][0])

    def _block(self, indent):
        self._skip_blank()
        if self.i >= len(self.lines):
            return None
        if self.lines[self.i][1].startswith("- ") or self.lines[self.i][1] == "-":
            return self._list(indent)
        return self._map(indent)

    def _block_scalar(self, parent_indent, style):
        buf, start_indent = [], None
        while self.i < len(self.lines):
            ind, _content, raw = self.lines[self.i]
            if ind is not None and ind <= parent_indent:
                break
            if ind is not None and start_indent is None:
                start_indent = ind
            buf.append(raw[start_indent:] if start_indent is not None and raw.strip() else "")
            self.i += 1
        while buf and not buf[-1]:
            buf.pop()
        return ("\n".join(buf) if style == "|" else " ".join(b for b in buf if b)) + "\n"

    def _value_after_key(self, rest, indent):
        if rest in ("|", "|-", ">", ">-"):
            v = self._block_scalar(indent, rest[0])
            return v.rstrip("\n") if rest.endswith("-") else v
        if rest != "":
            return _scalar(rest)
        self._skip_blank()
        if self.i < len(self.lines):
            nind, ncontent, _ = self.lines[self.i]
            if nind > indent or (nind == indent and ncontent.startswith("- ")):
                return self._block(nind)
        return None

    def _map(self, indent):
        out = {}
        while True:
            self._skip_blank()
            if self.i >= len(self.lines):
                break
            ind, content, _ = self.lines[self.i]
            if ind < indent:
                break
            if ind > indent:
                raise YamlError(f"unexpected indent at: {content!r}")
            if content.startswith("- "):
                break
            kv = _split_key(content)
            if kv is None:
                raise YamlError(f"expected 'key: value', got {content!r}")
            self.i += 1
            out[kv[0]] = self._value_after_key(kv[1], indent)
        return out

    def _list(self, indent):
        out = []
        while True:
            self._skip_blank()
            if self.i >= len(self.lines):
                break
            ind, content, _ = self.lines[self.i]
            if ind != indent or not (content.startswith("- ") or content == "-"):
                break
            item = content[1:].strip()
            self.i += 1
            if item == "":
                out.append(self._block(self.lines[self.i][0]) if self.i < len(self.lines) else None)
                continue
            kv = _split_key(item) if not item.startswith(("[", "{", '"', "'")) else None
            if kv is None:
                out.append(_scalar(item))
                continue
            # a mapping inside a list item: first key on the dash line
            sub_indent = indent + 2
            entry = {kv[0]: self._value_after_key(kv[1], sub_indent)}
            self._skip_blank()
            if self.i < len(self.lines) and self.lines[self.i][0] == sub_indent and not self.lines[self.i][1].startswith("- "):
                entry.update(self._map(sub_indent))
            out.append(entry)
        return out


def load(text: str):
    if _pyyaml is not None:
        data = _pyyaml.safe_load(text)
        return _dates_to_str(data)
    return _Parser(text).parse()


def _dates_to_str(obj):
    import datetime as _dt

    if isinstance(obj, (_dt.date, _dt.datetime)):
        return obj.isoformat().replace("+00:00", "Z")
    if isinstance(obj, dict):
        return {k: _dates_to_str(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_dates_to_str(v) for v in obj]
    return obj


def _dump_scalar(v) -> str:
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_dump_scalar(x) for x in v) + "]"
    s = str(v)
    if s == "" or re.search(r"[:#\[\]{},&*!|>'\"%@`]|^\s|\s$|^(null|true|false|~|-)$", s) or _INT.match(s) or _FLOAT.match(s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def dump(data: dict) -> str:
    """Flat-ish dump used for frontmatter and cards (mapping of scalars and lists)."""
    lines = []
    for k, v in data.items():
        if isinstance(v, dict):
            lines.append(f"{k}:")
            for k2, v2 in v.items():
                lines.append(f"  {k2}: {_dump_scalar(v2)}")
        elif isinstance(v, str) and "\n" in v:
            lines.append(f"{k}: |")
            lines.extend("  " + ln if ln else "" for ln in v.rstrip("\n").split("\n"))
        else:
            lines.append(f"{k}: {_dump_scalar(v)}")
    return "\n".join(lines) + "\n"
