"""P6.7: valid_from, valid_to, superseded_by, confirmed on cards and decision files. Run:
python3 -m unittest discover -s brain-tools/tests"""
import datetime as dt
import shutil
import tempfile
import unittest
from pathlib import Path

from test_core import LANES, NAME, brainlib, card_text, cards, make_brain, run_check

TODAY = dt.date(2026, 12, 17)


class CardTemporalTests(unittest.TestCase):
    def v(self, known=frozenset({"D-OL-001"}), **over):
        return cards.validate(cards.parse_card(NAME, card_text(**over)), LANES, "onelocal", False, LANES["external"],
                              known_ids=set(known), today=TODAY)

    def test_all_four_valid(self):
        c = self.v(valid_from="2026-12-01", valid_to="2027-01-01", superseded_by="D-OL-001", confirmed=True)
        self.assertTrue(c.ok, c.errors)
        self.assertEqual(c.warnings, [])

    def test_absent_is_fine(self):
        c = self.v()
        self.assertTrue(c.ok, c.errors)
        self.assertEqual(c.warnings, [])

    def test_utc_datetime_accepted(self):
        self.assertTrue(self.v(valid_from="2026-12-01T05:02:00Z").ok)

    def test_bad_date(self):
        for bad in ("17 Dec 2026", "2026-13-01", "2026-12-1"):
            c = self.v(valid_from=bad)
            self.assertTrue(any("not an ISO date" in e for e in c.errors), (bad, c.errors))

    def test_valid_to_before_valid_from(self):
        c = self.v(valid_from="2026-12-10", valid_to="2026-12-09")
        self.assertTrue(any("before valid_from" in e for e in c.errors), c.errors)

    def test_superseded_by_must_exist(self):
        c = self.v(superseded_by="D-OL-999")
        self.assertTrue(any("does not exist" in e for e in c.errors), c.errors)

    def test_superseded_by_must_be_an_id(self):
        c = self.v(superseded_by="the new one")
        self.assertTrue(any("one decision ID" in e for e in c.errors), c.errors)

    def test_superseded_by_unchecked_without_known_ids(self):
        c = cards.validate(cards.parse_card(NAME, card_text(superseded_by="D-OL-999")), LANES, "onelocal", False,
                           LANES["external"], today=TODAY)
        self.assertTrue(c.ok, c.errors)

    def test_confirmed_must_be_bool(self):
        c = self.v(confirmed="yes")
        self.assertTrue(any("true or false" in e for e in c.errors), c.errors)

    def test_expired_and_active_warns(self):
        c = self.v(valid_from="2026-11-01", valid_to="2026-12-01")
        self.assertTrue(c.ok, c.errors)
        self.assertTrue(any("has passed" in w for w in c.warnings), c.warnings)

    def test_expired_but_superseded_is_quiet(self):
        c = self.v(valid_from="2026-11-01", valid_to="2026-12-01", superseded_by="D-OL-001")
        self.assertEqual(c.warnings, [])


class DecisionTemporalCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.brain = make_brain(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, did, **over):
        meta = {"id": did, "title": "A", "status": "accepted", "lane": "development", "access": "team",
                "scope": "project", "decider": "lead-dev", "decided_at": "2026-12-01T00:00:00Z",
                "valid_from": "2026-12-01", "valid_to": None, "superseded_by": None, "confirmed_by": "lead-dev"}
        meta.update(over)
        (self.brain / f"decisions/{did}.md").write_text(brainlib.join_frontmatter(meta, "A.\n"))

    def test_good_decision_passes(self):
        self.write("D-TX-001", confirmed=True)
        code, out = run_check(self.brain, "--no-write")
        self.assertNotIn("D-TX-001", out)

    def test_decision_types_checked(self):
        self.write("D-TX-001", valid_from="Dec 1", confirmed="maybe")
        self.write("D-TX-002", valid_to="2026-11-01")
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("D-TX-001.md: valid_from: 'Dec 1' is not an ISO date", out)
        self.assertIn("D-TX-001.md: confirmed: 'maybe' must be true or false", out)
        self.assertIn("D-TX-002.md: valid_to 2026-11-01 is before valid_from", out)

    def test_expired_accepted_decision_warns(self):
        self.write("D-TX-001", valid_from="2026-01-01", valid_to="2026-02-01")
        code, out = run_check(self.brain, "--no-write")
        self.assertIn("warn  decisions/D-TX-001.md: valid_to 2026-02-01 has passed", out)

    def test_card_superseded_by_checked_against_decisions(self):
        self.write("D-TX-001")
        good = card_text(project="testx", superseded_by="D-TX-001", lane="development")
        (self.brain / "inbox" / NAME).write_text(good)
        code, out = run_check(self.brain, "--no-write")
        self.assertNotIn("does not exist", out)
        (self.brain / "inbox" / NAME).write_text(card_text(project="testx", superseded_by="D-TX-404"))
        code, out = run_check(self.brain, "--no-write")
        self.assertEqual(code, 1)
        self.assertIn("superseded_by names D-TX-404, which does not exist", out)
        code, out = run_check(self.brain, "--cards", str(self.brain / "inbox" / NAME))
        self.assertIn("D-TX-404, which does not exist", out)


if __name__ == "__main__":
    unittest.main()
