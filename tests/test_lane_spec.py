"""Lane spec v2 (schema/lane-spec-v2.md): warnings on v1 brains, errors on enforced lanes, generated ids.md."""
import shutil
import tempfile
import unittest
from pathlib import Path

from test_core import make_brain, run_check

SUMMARY = """---
id: TX-RESEARCH-SUMMARY
title: "Research lane: summary"
project: testx
lane: research
sublane: null
doc_type: summary
areas: []
access: team
owner: lead-dev
status: draft
audience: internal
last_reviewed: null
review_every_days: 30
links_to: []
source: null
source_sha: null
ingest: true
---
# Research lane

Competitors and experiments.
Open overview.md first.

## What lives here

- `overview.md`

## Consumers

- agents

Words: `wiki/glossary.md`.
"""

DECISION = """---
id: D-TX-007
title: Pick the faster model
status: accepted
lane: research
access: team
scope: project
decider: lead-dev
confirmed_by: "lead dev, chat"
decided_at: 2026-12-01
valid_from: 2026-12-01
valid_to: null
supersedes: []
superseded_by: null
affects: []
aliases: [Q9, F-B7]
---
# D-TX-007 · Pick the faster model

## Decision

Use the faster model.
"""


class LaneSpecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.brain = make_brain(self.tmp)
        self.manifest = self.brain / "schema/brain.manifest.yaml"
        self.lanes = self.brain / "schema/lanes.yaml"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def opt_in(self, enforce="[research]"):
        self.manifest.write_text(self.manifest.read_text() + f"lane_spec:\n  version: 2\n  enforce: {enforce}\n")

    def add_consumers(self, lane="research", extra=""):
        t = self.lanes.read_text()
        old = f"path: wiki/{lane}/, consumers: [agents, factories, people] }}"
        self.assertIn(old, t)  # the template names consumers on every lane line
        self.lanes.write_text(t.replace(old, old[:-2] + extra + " }"))

    def drop_consumers(self, lane="research"):
        t = self.lanes.read_text()
        self.lanes.write_text(t.replace(f"path: wiki/{lane}/, consumers: [agents, factories, people] }}", f"path: wiki/{lane}/ }}"))

    def test_v1_brain_warns_only(self):
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 0, out)
        self.assertIn("lane research (lane spec v2, not enforced)", out)
        self.assertIn("no wiki/research/summary.md", out)
        self.assertFalse((self.brain / "wiki/research/ids.md").exists())

    def test_enforced_lane_without_shape_fails(self):
        self.opt_in()
        self.drop_consumers()
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("lane research (lane spec v2): no wiki/research/summary.md", out)
        self.assertIn("lane research (lane spec v2): its line in schema/lanes.yaml names no consumers", out)
        self.assertIn("lane product (lane spec v2, not enforced)", out)  # other lanes stay warnings

    def test_unknown_enforced_lane(self):
        self.opt_in("[sales]")
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("lane_spec enforce names 'sales'", out)

    def test_full_lane_passes_and_ids_generated(self):
        self.opt_in()
        self.add_consumers()
        (self.brain / "wiki/research/summary.md").write_text(SUMMARY)
        (self.brain / "decisions/D-TX-007.md").write_text(DECISION)
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)  # ids.md not generated yet
        self.assertIn("wiki/research/ids.md is out of date", out)
        code, out = run_check(self.brain)
        self.assertEqual(code, 0, out)
        ids = (self.brain / "wiki/research/ids.md").read_text()
        self.assertIn("| TX-RESEARCH-SUMMARY | Research lane: summary | `wiki/research/summary.md` |", ids)
        self.assertIn("## Decisions 000-049", ids)
        self.assertIn("| D-TX-007 | Pick the faster model | accepted | Q9, F-B7 | `decisions/D-TX-007.md#decision` |", ids)
        self.assertTrue((self.brain / "wiki/product/ids.md").exists())  # every lane gets one in a v2 brain
        self.assertIn("(wiki/research/ids.md) | TX-IDS-RESEARCH |", (self.brain / "index.md").read_text())
        self.assertIn("The lane has no summary.md yet", (self.brain / "wiki/product/ids.md").read_text())
        self.assertEqual(run_check(self.brain, "--no-write")[0], 0)  # one run is enough: stable
        self.assertNotIn("lane research (lane spec v2)", run_check(self.brain, "--no-write")[1])

    def test_ids_must_be_current(self):
        self.opt_in()
        self.add_consumers()
        (self.brain / "wiki/research/summary.md").write_text(SUMMARY)
        self.assertEqual(run_check(self.brain)[0], 0)
        p = self.brain / "wiki/research/ids.md"
        p.write_text(p.read_text().replace("Research lane: summary", "edited by hand"))
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("wiki/research/ids.md is out of date", out)

    def test_summary_shape_errors(self):
        self.opt_in()
        self.add_consumers()
        bad = SUMMARY.replace("Open overview.md first.", "Two.\nThree.\nFour.").replace("## Consumers", "## Readers")
        (self.brain / "wiki/research/summary.md").write_text(bad.replace("`wiki/glossary.md`", "the word list"))
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        for want in ("is 4 lines (1 to 3)", "no '## Consumers' section", "does not link the glossary"):
            self.assertIn(want, out)

    def test_folder_doc_types_and_dirs_override(self):
        self.opt_in()
        self.add_consumers(extra=", dirs: { areas: apps/, procedures: how/ }")
        (self.brain / "wiki/research/summary.md").write_text(SUMMARY)
        page = SUMMARY.replace("TX-RESEARCH-SUMMARY", "TX-RES-X").replace("doc_type: summary", "doc_type: research")
        for d in ("how", "apps"):
            (self.brain / f"wiki/research/{d}").mkdir()
            (self.brain / f"wiki/research/{d}/x.md").write_text(page.replace("TX-RES-X", f"TX-RES-{d.upper()}"))
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("wiki/research/how/x.md: pages in procedures (how/) are doc_type procedure", out)
        self.assertNotIn("apps/x.md: pages in", out)  # areas take any doc_type

    def test_long_hand_written_page_warns(self):
        p = self.brain / "wiki/research/overview.md"
        p.write_text(p.read_text() + "\n".join(f"line {i}" for i in range(320)) + "\n")
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 0, out)
        self.assertIn("a hand-written page stays under 300", out)
        gen = self.brain / "wiki/research/overview.md"
        gen.write_text(gen.read_text().replace("source: null\nsource_sha: null", "source: x@y\nsource_sha: abc"))
        self.assertNotIn("a hand-written page stays under 300", run_check(self.brain, "--no-write")[1])


if __name__ == "__main__":
    unittest.main()
