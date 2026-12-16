"""Tests for bin/audit.py (plan 3.1 control 2, 3.4, 7.8 rule 2 / acceptance test 10, 14.9, 15.1)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures_git as fx  # noqa: E402

audit = fx.load_bin("audit.py")
ghapi = sys.modules["ghapi"]


class AuditBase(unittest.TestCase):
    def setUp(self):
        self.ws = fx.Workspace()
        self.brain = fx.make_brain(self.ws.tmp, "demo", "DM", self.ws.matrix)
        self.ws.add({"name": "demo-brain", "github": "proviyaa/demo-brain", "path": "demo-brain", "prefix": "DM"})
        self.cfg = str(self.ws.config())
        self.run_audit()   # baseline

    def tearDown(self):
        audit.GitHub = ghapi.GitHub
        self.ws.cleanup()

    def run_audit(self, offline=True) -> dict:
        out = self.ws.tmp / "audit.json"
        args = ["run", "--config", self.cfg, "--json", str(out), "--md", str(self.ws.tmp / "audit.md")]
        audit.main(args + (["--offline"] if offline else []))
        return json.loads(out.read_text())

    def kinds(self, report, sha=None) -> set[str]:
        return {f["kind"] for f in report["flags"] if sha is None or f["sha"] == sha}

    def held(self) -> dict:
        return json.loads((self.ws.tmp / "state" / "held.json").read_text())["held"]


class OfflineAudit(AuditBase):
    def test_baseline_has_no_flags(self):
        rep = self.run_audit()
        self.assertEqual(rep["flags"], [])
        self.assertEqual(self.held(), {})

    def test_direct_push_flagged_and_held(self):
        sha = fx.append_log(self.brain, "2026-12-16: pushed straight to main")
        rep = self.run_audit()
        self.assertIn("direct-push", self.kinds(rep, sha))
        self.assertIn("unsigned", self.kinds(rep, sha))           # Q11: a warning, not a hold
        self.assertIn(sha, self.held())
        self.assertEqual(self.held()[sha]["flags"], ["direct-push"])
        self.assertTrue(audit.is_held(audit.load_config(self.cfg), sha))
        md = (self.ws.tmp / "audit.md").read_text()
        self.assertIn("## Audit", md)
        self.assertIn("direct-push", md)

    def test_merged_pr_is_not_a_direct_push(self):
        fx.append_log(self.brain, "2026-12-16: via PR", branch="brain/lead/log")
        merge = fx.merge_pr(self.brain, "brain/lead/log", 3)
        rep = self.run_audit()
        self.assertNotIn("direct-push", self.kinds(rep))
        self.assertNotIn("check-failed", self.kinds(rep))
        self.assertIn("review-not-checked", self.kinds(rep, merge))   # offline: approvals cannot be seen
        self.assertEqual(self.held(), {})

    def test_check_failure_is_held(self):
        fx.commit(self.brain, {"wiki/development/broken.md": "no frontmatter here\n"}, "broken page", branch="brain/lead/bad")
        merge = fx.merge_pr(self.brain, "brain/lead/bad", 4)
        rep = self.run_audit()
        self.assertIn("check-failed", self.kinds(rep, merge))
        self.assertIn(merge, self.held())

    def test_unsigned_unknown_author_and_signed(self):
        key, line = fx.ssh_key(self.ws.tmp, "lead@proviyaa.com")
        self.ws.signers.write_text(line + "\n")
        signed = fx.append_log(self.brain, "2026-12-16: signed", branch="brain/lead/signed", sign_key=key)
        fx.merge_pr(self.brain, "brain/lead/signed", 5)
        stranger = fx.append_log(self.brain, "2026-12-16: from a machine name", branch="brain/x/y", person="stranger")
        fx.merge_pr(self.brain, "brain/x/y", 6)
        rep = self.run_audit()
        self.assertNotIn("unsigned", self.kinds(rep, signed))
        self.assertNotIn("unknown-signer", self.kinds(rep, signed))
        self.assertIn("unsigned", self.kinds(rep, stranger))
        self.assertIn("unknown-author", self.kinds(rep, stranger))
        self.assertNotIn(stranger, self.held())                    # flag, not block (Q11)

    def test_bot_outside_inbox_and_bot_branches(self):
        on_main = fx.append_log(self.brain, "2026-12-16: bot on main", person="bot")
        on_feature = fx.append_log(self.brain, "2026-12-16: bot on feature", branch="claude/feature", person="bot")
        on_bot = fx.append_log(self.brain, "2026-12-16: bot on its branch", branch="bot/confirm-lead-dev", person="bot")
        on_inbox_bot = fx.append_log(self.brain, "2026-12-16: bot on inbox", branch="inbox", person="bot")
        on_inbox_human = fx.append_log(self.brain, "2026-12-16: human on inbox", branch="inbox", person="intern")
        rep = self.run_audit()
        self.assertIn("bot-outside-lanes", self.kinds(rep, on_main))
        self.assertNotIn("direct-push", self.kinds(rep, on_main))
        self.assertIn("bot-outside-lanes", self.kinds(rep, on_feature))
        self.assertEqual(self.kinds(rep, on_bot), set())
        self.assertEqual(self.kinds(rep, on_inbox_bot), set())
        self.assertIn("non-bot-on-inbox", self.kinds(rep, on_inbox_human))
        rep2 = self.run_audit()                                   # branch watermarks: not flagged twice
        self.assertNotIn("non-bot-on-inbox", self.kinds(rep2))

    def test_force_push_flagged(self):
        fx.append_log(self.brain, "2026-12-16: will be rewritten")
        self.run_audit()
        fx.git(self.brain, "reset", "-q", "--hard", "HEAD~1")
        new = fx.append_log(self.brain, "2026-12-16: rewritten history")
        rep = self.run_audit()
        self.assertIn("force-push", self.kinds(rep, new))
        self.assertIn(new, self.held())

    def test_force_push_against_mirror(self):
        mirror = self.ws.tmp / "mirror.git"
        fx.git(self.ws.tmp, "clone", "-q", "--mirror", str(self.brain), str(mirror))
        self.ws.repos[0]["mirror"] = "mirror.git"
        self.cfg = str(self.ws.config())
        fx.git(self.brain, "commit", "-q", "--amend", "-m", "rewritten first commit")
        rep = self.run_audit()
        self.assertIn("force-push", self.kinds(rep))

    def test_held_list_respected_and_cleared(self):
        sha = fx.append_log(self.brain, "2026-12-16: direct")
        self.run_audit()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            audit.main(["held", "--config", self.cfg])
        self.assertIn(sha, buf.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(audit.main(["clear", "--config", self.cfg, sha[:10], "--by", "lead"]), 0)
        self.assertEqual(self.held(), {})
        cleared = json.loads((self.ws.tmp / "state" / "held.json").read_text())["cleared"]
        self.assertEqual(cleared[sha]["cleared_by"], "lead")
        self.assertFalse(audit.is_held(audit.load_config(self.cfg), sha))
        held = audit.load_held(audit.load_config(self.cfg))       # a cleared commit is never re-held
        audit.update_held(held, [audit.Flag("demo-brain", sha, "direct-push", audit.HOLD, "again")])
        self.assertNotIn(sha, held["held"])

    def test_revert_needs_yes_and_never_touches_main(self):
        sha = fx.append_log(self.brain, "2026-12-16: bad")
        main_before = fx.git(self.brain, "rev-parse", "main")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            audit.main(["revert", "--config", self.cfg, "--repo", "demo-brain", sha])
        self.assertIn("NEEDS LEAD'S YES", out.getvalue())
        self.assertNotIn(f"bot/revert-{sha[:12]}", fx.git(self.brain, "branch"))
        with contextlib.redirect_stdout(io.StringIO()):
            audit.main(["revert", "--config", self.cfg, "--repo", "demo-brain", sha, "--yes", "--offline"])
        branch = f"bot/revert-{sha[:12]}"
        self.assertIn(branch, fx.git(self.brain, "branch"))
        self.assertEqual(fx.git(self.brain, "rev-parse", "main"), main_before)
        log = sorted((self.brain / "log").glob("*.md"))[0].name
        self.assertNotIn("2026-12-16: bad", fx.git(self.brain, "show", f"{branch}:log/{log}"))
        self.assertEqual(fx.git(self.brain, "log", "-1", "--format=%an", branch), "proviyaa-brain-bot[bot]")

    def test_brand_wide_merge_held_offline(self):
        ulid = fx.ULIDS[0]
        text = fx.decision("D-DM-001", "Logo uses the new wordmark", lane="design", aliases=f"[{ulid}]",
                           brand_wide="true")
        fx.commit(self.brain, {"decisions/D-DM-001.md": text}, "add decision", branch="bot/confirm-lead-dev", person="bot")
        fx.regen(self.brain, "bot/confirm-lead-dev", person="bot")
        merge = fx.merge_pr(self.brain, "bot/confirm-lead-dev", 7)
        rep = self.run_audit()
        self.assertIn("brand-wide-unapproved", self.kinds(rep, merge))
        self.assertNotIn("check-failed", self.kinds(rep, merge))
        self.assertIn(merge, self.held())


class OnlineAudit(AuditBase):
    """PR, review and comment data come from a fake GitHub transport."""

    def setUp(self):
        super().setUp()
        os.environ["GITHUB_TOKEN"] = "test-token-value"
        self.fake = fx.FakeTransport()
        self.fake.add("GET", r"/repos/proviyaa/demo-brain/commits/[0-9a-f]+",
                      lambda p, b: {"author": {"login": self.head_author}, "committer": {"login": self.head_author},
                                    "commit": {"verification": {"verified": False}}})
        self.fake.add("GET", r"/repos/proviyaa/demo-brain/pulls/\d+/comments", [])
        self.fake.add("GET", r"/repos/proviyaa/demo-brain/issues/\d+/comments", lambda p, b: self.comments)
        self.fake.add("GET", r"/repos/proviyaa/demo-brain/pulls/\d+/reviews", lambda p, b: self.reviews)
        self.fake.add("GET", r"/repos/proviyaa/demo-brain/commits/[0-9a-f]+/pulls",
                      lambda p, b: [self.pr] if self.pr and p.split("/")[5] == self.landing else [])
        self.head_author, self.reviews, self.comments, self.pr, self.landing = "lead-login", [], [], None, None
        audit.GitHub = lambda env: ghapi.GitHub(env, transport=self.fake, sleep=lambda s: None)

    def tearDown(self):
        os.environ.pop("GITHUB_TOKEN", None)
        super().tearDown()

    def merged(self, branch="brain/lead/log", number=8, person="lead"):
        head = fx.append_log(self.brain, f"2026-12-16: change on {branch}", branch=branch, person=person)
        self.landing = fx.merge_pr(self.brain, branch, number)
        self.pr = {"number": number, "merged_at": "2026-12-16T05:00:00Z", "base": {"ref": "main"},
                   "head": {"ref": branch, "sha": head}}
        return head

    def test_self_approved_merge_flagged(self):
        head = self.merged()
        self.head_author = "lead-login"
        self.reviews = [{"user": {"login": "lead-login"}, "state": "APPROVED", "commit_id": head}]
        rep = self.run_audit(offline=False)
        self.assertIn("self-approval", self.kinds(rep, self.landing))
        self.assertIn(self.landing, self.held())

    def test_code_owner_approval_passes(self):
        head = self.merged(person="senior")
        self.head_author = "senior-login"
        self.reviews = [{"user": {"login": "lead-login"}, "state": "APPROVED", "commit_id": head}]
        rep = self.run_audit(offline=False)
        self.assertFalse({"self-approval", "no-codeowner-approval", "direct-push"} & self.kinds(rep))
        self.assertEqual(self.held(), {})

    def test_intern_and_stale_approvals_do_not_count(self):
        head = self.merged(person="senior")
        self.head_author = "senior-login"
        self.reviews = [{"user": {"login": "intern-login"}, "state": "APPROVED", "commit_id": head},
                        {"user": {"login": "lead-login"}, "state": "APPROVED", "commit_id": "0" * 40}]
        rep = self.run_audit(offline=False)
        flags = [f for f in rep["flags"] if f["kind"] == "no-codeowner-approval"]
        self.assertEqual(len(flags), 1)
        self.assertIn("intern", flags[0]["detail"])
        self.assertIn("stale", flags[0]["detail"])

    def test_message_claiming_a_pr_is_still_a_direct_push_online(self):
        fx.commit(self.brain, {}, "Merge pull request #99 from proviyaa/fake")
        rep = self.run_audit(offline=False)
        self.assertIn("direct-push", self.kinds(rep))

    def _brand_confirm_pr(self):
        ulid = fx.ULIDS[1]
        text = fx.decision("D-DM-001", "Logo uses the new wordmark", lane="design", aliases=f"[{ulid}]",
                           brand_wide="true")
        head = fx.commit(self.brain, {"decisions/D-DM-001.md": text}, "apply", branch="bot/confirm-lead-dev", person="bot")
        head = fx.regen(self.brain, "bot/confirm-lead-dev", person="bot") or head
        self.landing = fx.merge_pr(self.brain, "bot/confirm-lead-dev", 9)
        self.pr = {"number": 9, "merged_at": "2026-12-16T05:00:00Z", "base": {"ref": "main"},
                   "head": {"ref": "bot/confirm-lead-dev", "sha": head}}
        self.head_author = "proviyaa-brain-bot[bot]"
        self.reviews = [{"user": {"login": "lead-login"}, "state": "APPROVED", "commit_id": head, "body": ""}]
        return ulid

    def test_brand_wide_batch_tick_flagged(self):          # acceptance test 10
        self._brand_confirm_pr()
        rep = self.run_audit(offline=False)
        self.assertIn("brand-wide-unapproved", self.kinds(rep, self.landing))
        self.assertNotIn("no-codeowner-approval", self.kinds(rep, self.landing))   # the decider approved
        self.assertIn(self.landing, self.held())

    def test_brand_wide_with_separate_comment_passes(self):
        ulid = self._brand_confirm_pr()
        self.comments = [{"user": {"login": "lead-login"}, "body": f"approve BRAND-WIDE {ulid}"}]
        rep = self.run_audit(offline=False)
        self.assertNotIn("brand-wide-unapproved", self.kinds(rep))
        self.assertEqual(self.held(), {})

    def test_confirm_pr_approved_by_non_decider_flagged(self):
        self._brand_confirm_pr()
        self.reviews = [{"user": {"login": "founder-login"}, "state": "APPROVED", "commit_id": self.pr["head"]["sha"]}]
        rep = self.run_audit(offline=False)
        self.assertIn("no-codeowner-approval", self.kinds(rep, self.landing))

    def test_token_never_in_requests_log_or_repr(self):
        self.merged()
        self.run_audit(offline=False)
        gh = ghapi.GitHub("GITHUB_TOKEN", transport=self.fake)
        self.assertNotIn("test-token-value", repr(gh))
        md = (self.ws.tmp / "audit.md").read_text() + (self.ws.tmp / "audit.json").read_text()
        self.assertNotIn("test-token-value", md)
        self.assertTrue(all(h.get("Authorization") == "Bearer test-token-value" for _m, _p, _b, h in self.fake.calls))


class OwnerRules(unittest.TestCase):
    def test_last_match_wins(self):
        rules = audit.owner_rules("*  @lead\n/wiki/business/  @founder\n/decisions/  @lead\n")
        self.assertEqual(audit.owners_for(rules, "wiki/business/pricing.md"), {"founder"})
        self.assertEqual(audit.owners_for(rules, "log/2026-12.md"), {"lead"})
        self.assertEqual(audit.owners_for(rules, "decisions/D-OL-001.md"), {"lead"})


if __name__ == "__main__":
    unittest.main()
