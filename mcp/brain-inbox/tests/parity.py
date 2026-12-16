"""Run fixture cards through brain-tools/lib/cards.py and print the outcome as JSON (used by parity.test.js).

stdin: {"cases": [{name, path, fields, ctx}], "rendered": [{name, path, text, ctx}]}
"rendered" holds card files written by the JS server: they are parsed with parse_card() first.
Scan errors drop the masked excerpt, because the JS port never echoes any matched text.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "lib"))
import cards  # noqa: E402

EXCERPT = re.compile(r"^(\w+ pattern '[^']+' found) \(.*\)(: cards never hold.*)$", re.S)


def outcome(card, ctx):
    cards.validate(card, ctx["lanes"], ctx["project"], ctx["restricted"], ctx["external_ids"])
    return {
        "errors": [EXCERPT.sub(r"\1\2", e) for e in card.errors],
        "notes": card.notes,
        "fields": card.fields,
        "route": cards.route(card),
        "dedupe_key": cards.dedupe_key(card),
    }


def main():
    data = json.load(sys.stdin)
    out = {"cases": {}, "rendered": {}}
    for c in data["cases"]:
        card = cards.Card(c["path"], dict(c["fields"]), "")
        card.fields = dict(c["fields"])
        out["cases"][c["name"]] = outcome(card, c["ctx"])
    for r in data.get("rendered", []):
        card = cards.parse_card(r["path"], r["text"])
        out["rendered"][r["name"]] = {"parse_errors": list(card.errors), **outcome(card, r["ctx"])}
    json.dump(out, sys.stdout, ensure_ascii=False)


main()
