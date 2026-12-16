"""Tests for bin/render-digest.py (plan 5.1, 9.2). Run: python3 -m unittest discover -s brain-tools/tests"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN.parent / "lib"))


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


digest = _load("render_digest", "render-digest.py")

MANIFEST = "project: onelocal\nprefix: OL\ninclude:\n  - path: \"wiki/**/*.md\"\n"
LANES = "lanes:\n  product: {owner: founder}\n  development: {owner: lead-dev}\n  business: {owner: founder}\n"


def page(pid, lane, areas=(), access="team", status="canonical"):
    return (f"---\nid: {pid}\ntitle: {pid}\nproject: onelocal\nlane: {lane}\ndoc_type: system\n"
            f"areas: [{', '.join(areas)}]\naccess: {access}\nowner: lead-dev\nstatus: {status}\n"
            f"last_reviewed: null\nreview_every_days: 30\n---\n# {pid}\n\nBody.\n")


def decision(did, title, when, lane="development", status="accepted", access="team", areas=(), affects=(),
             stub=False, superseded_by=None, valid_to=None):
    lines = [f"id: {did}", f"title: {title}", f"status: {status}", f"lane: {lane}", f"access: {access}",
             "scope: project", "decider: lead-dev", "confirmed_by: lead-dev", f"decided_at: {when}T05:00:00Z",
             f"valid_from: {when}", f"valid_to: {valid_to or 'null'}", f"superseded_by: {superseded_by or 'null'}",
             f"areas: [{', '.join(areas)}]", f"affects: [{', '.join(affects)}]"]
    if stub:
        lines.append("stub: true")
    body = "Restricted: see restricted brain." if stub else "Decision. Why. Rejected. Links."
    return "---\n" + "\n".join(lines) + "\n---\n" + body + "\n"


AGENTS = """# one-local-server

Project rules here.

## Brain Contract v1 (every agent, every tool)
1. READ ORDER: ...
"""


class DigestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.brain = root / "onelocal-brain"
        self.repo = root / "one-local-server"
        for d in ("schema", "wiki/development", "wiki/product", "wiki/rules", "decisions"):
            (self.brain / d).mkdir(parents=True)
        self.repo.mkdir()
        (self.brain / "schema/brain.manifest.yaml").write_text(MANIFEST)
        (self.brain / "schema/lanes.yaml").write_text(LANES)
        (self.brain / "index.md").write_text("# index\n")
        (self.brain / "wiki/rules/index.md").write_text("# rules\n")
        (self.brain / "wiki/development/state.md").write_text(page("OL-STATE", "development", ["rider-app"]))
        (self.brain / "wiki/development/system.md").write_text(page("OL-SYSTEM", "development"))
        (self.brain / "wiki/product/plan.md").write_text(page("OL-PLAN", "product", ["customer-app"]))
        self.add("D-OL-001", "Rider payouts settle weekly", "2026-11-01", areas=["rider-app"])
        self.add("D-OL-002", "Customer app uses Hindi and English", "2026-12-10", areas=["customer-app"])
        self.add("D-OL-003", "Founder salary bands", "2026-12-11", access="leads", stub=True, lane="business")
        self.add("D-OL-004", "Old cash rule", "2026-12-12", status="superseded", superseded_by="D-OL-005", valid_to="2026-12-13")
        self.add("D-OL-005", "New cash rule for riders", "2026-12-13", affects=["OL-STATE"])
        self.add("D-OL-006", "Rejected idea", "2026-12-14", status="rejected")
        (self.repo / "AGENTS.md").write_text(AGENTS)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, did, title, when, **kw):
        (self.brain / "decisions" / f"{did}.md").write_text(decision(did, title, when, **kw))

    def run_tool(self, *extra) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = digest.main(["--brain", str(self.brain), "--repo", str(self.repo), "--areas", "rider-app", *extra])
        return code, out.getvalue()

    def block(self) -> str:
        text = (self.repo / "AGENTS.md").read_text()
        return text[text.index(digest.START):text.index(digest.END) + len(digest.END)]


class TestDigestContent(DigestBase):
    def test_content_and_exclusions(self):
        code, out = self.run_tool()
        self.assertEqual(code, 0, out)
        self.assertIn("GENERATED, do not edit", out)
        self.assertIn("Lanes (pages): product 1 · development 2 · business 0", out)
        self.assertIn("`../onelocal-brain/index.md`", out)
        self.assertIn("state `../onelocal-brain/wiki/development/state.md`", out)
        self.assertIn("rules `../onelocal-brain/wiki/rules/index.md`", out)
        self.assertIn("Made from brain commit none.", out)
        self.assertRegex(out, r"digest-sha: [0-9a-f]{40}")
        self.assertNotIn("Founder salary", out)              # access: leads stub
        self.assertNotIn("D-OL-003", out)
        self.assertNotIn("Old cash rule", out)               # superseded
        self.assertNotIn("Rejected idea", out)               # rejected

    def test_area_ranking(self):
        code, out = self.run_tool()
        lines = [ln for ln in out.splitlines() if ln.startswith("- D-OL-")]
        ids = [ln.split()[1] for ln in lines]
        # own area match first, then a match through an affected page, then the rest newest first
        self.assertEqual(ids, ["D-OL-001", "D-OL-005", "D-OL-002"])

    def test_top_ten_only(self):
        for k in range(20):
            self.add(f"D-OL-1{k:02d}", f"Filler decision {k}", f"2026-10-{k + 1:02d}")
        code, out = self.run_tool()
        self.assertEqual(sum(1 for ln in out.splitlines() if ln.startswith("- D-OL-")), digest.MAX_DECISIONS)
        self.assertIn("D-OL-001", out)                       # the area match survives the cut

    def test_size_cap(self):
        old = digest.MAX_BYTES
        digest.MAX_BYTES = 400
        try:
            code, out = self.run_tool("--write")
        finally:
            digest.MAX_BYTES = old
        self.assertEqual(code, 2)
        self.assertIn("byte budget", out)
        self.assertNotIn(digest.START, (self.repo / "AGENTS.md").read_text())

    def test_real_size_within_budget(self):
        for k in range(20):
            self.add(f"D-OL-2{k:02d}", "A very long decision title " * 8, f"2026-09-{k + 1:02d}", areas=["rider-app"])
        code, out = self.run_tool("--write")
        self.assertEqual(code, 0, out)
        self.assertLessEqual(len(self.block().encode()), 3072)

    def test_refuses_restricted_brain(self):
        (self.brain / "schema/brain.manifest.yaml").write_text(MANIFEST + "restricted: true\n")
        code, out = self.run_tool()
        self.assertEqual(code, 2)
        self.assertIn("restricted", out)


class TestDigestWriteAndCheck(DigestBase):
    def test_write_inserts_before_contract(self):
        self.assertEqual(self.run_tool("--check")[0], 1)    # missing block
        code, out = self.run_tool("--write")
        self.assertEqual(code, 0, out)
        text = (self.repo / "AGENTS.md").read_text()
        self.assertLess(text.index(digest.START), text.index("## Brain Contract v1"))
        self.assertLess(text.index("Project rules here."), text.index(digest.START))
        self.assertEqual(self.run_tool("--check")[0], 0)
        # writing again changes nothing
        self.run_tool("--write")
        self.assertEqual((self.repo / "AGENTS.md").read_text(), text)

    def test_write_replaces_existing_block(self):
        self.run_tool("--write")
        self.add("D-OL-007", "Riders see cash due on home", "2026-12-15", areas=["rider-app"])
        self.assertEqual(self.run_tool("--check")[0], 1)    # out of date vs the brain
        self.run_tool("--write")
        text = (self.repo / "AGENTS.md").read_text()
        self.assertEqual(text.count(digest.START), 1)
        self.assertIn("D-OL-007", text)
        self.assertEqual(self.run_tool("--check")[0], 0)

    def test_check_detects_hand_edit(self):
        self.run_tool("--write")
        p = self.repo / "AGENTS.md"
        p.write_text(p.read_text().replace("Rider payouts settle weekly", "Rider payouts settle daily"))
        code, out = self.run_tool("--check")
        self.assertEqual(code, 1)
        self.assertIn("edited by hand", out)

    def test_appends_when_no_contract_heading(self):
        (self.repo / "AGENTS.md").write_text("# repo\n\nRules.\n")
        self.run_tool("--write")
        text = (self.repo / "AGENTS.md").read_text()
        self.assertTrue(text.rstrip().endswith(digest.END))
        self.assertEqual(self.run_tool("--check")[0], 0)


if __name__ == "__main__":
    unittest.main()
