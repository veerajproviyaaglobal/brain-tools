"""Tests for bin/decision-scan.py (plan 7.3 to 7.8) and lib/ghapi.py.

Loop acceptance tests covered: 1 (two cards same minute), 2 (offline card lands later), 7 (intern -> proposal),
8 (scope asset rejected), 9 (external -> proposal), 10 (BRAND-WIDE needs its own comment; the audit side is in
test_audit.py). Also: ID assignment with a competing open PR, empty night -> no PR, rejections, SLA -> OD-n,
conflicts, routing (company / leads / code repos), dedupe, sessions JSON, standups, online paths via a fake transport.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures_git as fx  # noqa: E402

ds = fx.load_bin("decision-scan.py")
ghapi = sys.modules["ghapi"]
NOW = "2026-12-17T20:30:00Z"


class ScanBase(unittest.TestCase):
    def setUp(self):
        self.ws = fx.Workspace()
        self.brain = fx.make_brain(self.ws.tmp, "demo", "DM", self.ws.matrix)
        self.ws.add({"name": "demo-brain", "path": "demo-brain", "prefix": "DM"})
        self.cfg = str(self.ws.config())

    def tearDown(self):
        ds.GitHub = ghapi.GitHub
        self.ws.cleanup()

    def scan(self, cmd="run", now=NOW, *extra) -> dict:
        out = self.ws.tmp / "scan.json"
        ds.main([cmd, "--config", self.cfg, "--offline", "--json", str(out), "--now", now, *extra])
        return json.loads(out.read_text())

    def add_card(self, branch, ulid, title, repo=None, folder="inbox", **kw):
        name, text = fx.card(ulid, title, **kw)
        return fx.commit(repo or self.brain, {f"{folder}/{name}": text}, f"card {ulid}", branch=branch), name

    def pr_file(self, decider, repo="demo-brain") -> Path:
        return self.ws.tmp / "out" / "prs" / repo / f"bot__confirm-{decider}.json"

    def pr(self, decider, repo="demo-brain") -> dict:
        return json.loads(self.pr_file(decider, repo).read_text())

    def tick(self, decider, ulid, action="accept", repo="demo-brain", comment=None):
        p = self.pr_file(decider, repo)
        pr = json.loads(p.read_text())
        old = f"- [ ] {action} `{ulid}`"
        self.assertIn(old, pr["body"])
        pr["body"] = pr["body"].replace(old, f"- [x] {action} `{ulid}`")
        if comment:
            pr["comments"].append(comment)
        p.write_text(json.dumps(pr))

    def merge(self, decider, number=None, repo_path=None, repo="demo-brain"):
        p = self.pr_file(decider, repo)
        pr = json.loads(p.read_text())
        fx.merge_pr(repo_path or self.brain, f"bot/confirm-{decider}", number or pr["number"])
        pr["state"] = "merged"
        p.write_text(json.dumps(pr))

    def check_branch(self, branch, repo=None):
        repo = repo or self.brain
        fx.git(repo, "checkout", "-q", branch)
        try:
            r = subprocess.run(["python3", str(fx.BIN / "check.py"), "--root", str(repo), "--no-write", "--quiet"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        finally:
            fx.git(repo, "checkout", "-q", "main")

    def show(self, ref, path, repo=None):
        return fx.git(repo or self.brain, "show", f"{ref}:{path}")


class LoopTests(ScanBase):
    def test_1_two_cards_same_minute_no_conflict(self):
        self.add_card("claude/session-a", fx.ULIDS[0], "Cache product images on device", tool="claude-code")
        self.add_card("codex/task-b", fx.ULIDS[1], "Retry failed payments twice", tool="codex")
        out = self.scan()
        self.assertEqual(out["errors"], [])
        pr = self.pr("lead-dev")
        self.assertIn(fx.ULIDS[0], pr["body"])
        self.assertIn(fx.ULIDS[1], pr["body"])
        self.assertNotIn("may reverse", pr["body"])
        self.assertNotIn("possible duplicate", pr["body"])
        files = fx.git(self.brain, "ls-tree", "--name-only", "bot/confirm-lead-dev:inbox")
        self.assertIn(fx.ULIDS[0], files)
        self.assertIn(fx.ULIDS[1], files)
        self.check_branch("bot/confirm-lead-dev")
        self.assertEqual(fx.git(self.brain, "log", "-1", "--format=%an", "bot/confirm-lead-dev"), "proviyaa-brain-bot[bot]")

    def test_2_offline_card_lands_later_same_rolling_pr(self):
        self.add_card("claude/a", fx.ULIDS[0], "Use one rolling PR per decider")
        self.scan()
        first = self.pr("lead-dev")
        self.tick("lead-dev", fx.ULIDS[0], "accept")
        # the offline laptop reconnects a day later and pushes its card
        self.add_card("codex/offline", fx.ULIDS[1], "Keep the offline queue on the phone", stamp="2026-12-16T0503Z")
        self.scan("run", NOW, "--no-apply")
        pr = self.pr("lead-dev")
        self.assertEqual(pr["number"], first["number"])
        self.assertIn(fx.ULIDS[1], pr["body"])
        self.assertIn(f"- [x] accept `{fx.ULIDS[0]}`", pr["body"])   # ticks survive the nightly rebuild

    def test_7_intern_card_arrives_as_proposal(self):
        self.add_card("brain/intern/x", fx.ULIDS[2], "Show delivery ETA on the cart", proposed_by="intern@m2",
                      kind="decision")
        self.scan()
        body = self.pr("lead-dev")["body"]
        self.assertIn("kind: proposal", body)
        self.assertIn("proposed_by: intern@m2", body)

    def test_8_scope_asset_rejected_as_issue(self):
        self.add_card("claude/a", fx.ULIDS[3], "Banner colours for one post", scope="asset")
        out = self.scan()
        self.assertEqual(len(out["invalid"]), 1)
        self.assertTrue(any("asset" in e for e in out["invalid"][0]["errors"]))
        issues = json.loads((self.ws.tmp / "out" / "prs" / "demo-brain" / "issues.json").read_text())
        self.assertIn(fx.ULIDS[3], issues[0]["title"])
        self.assertFalse(self.pr_file("lead-dev").exists())
        self.scan()      # an open issue is not filed twice
        self.assertEqual(len(json.loads((self.ws.tmp / "out" / "prs" / "demo-brain" / "issues.json").read_text())), 1)

    def test_9_external_forced_to_proposal(self):
        self.add_card("claude/a", fx.ULIDS[4], "Use rounded icons in the menu", proposed_by="external:agency-x",
                      kind="decision", lane="design")
        self.scan()
        body = self.pr("lead-dev")["body"]
        self.assertIn("kind: proposal", body)
        self.assertIn("external:agency-x", body)

    def test_10_brand_wide_needs_its_own_comment(self):
        main_dec = fx.decision("D-DM-001", "Old blue palette", lane="design")
        fx.commit(self.brain, {"decisions/D-DM-001.md": main_dec}, "seed decision")
        fx.regen(self.brain)
        self.add_card("claude/brand", fx.ULIDS[5], "New logo wordmark for the app", lane="design",
                      supersedes=["D-DM-001"], decision="The logo becomes the green wordmark everywhere.")
        self.add_card("claude/other", fx.ULIDS[6], "Retry failed payments twice")
        self.scan()
        body = self.pr("lead-dev")["body"]
        self.assertLess(body.index("BRAND-WIDE"), body.index("## Cards"))
        self.assertIn("approve BRAND-WIDE <ULID>", body)
        self.tick("lead-dev", fx.ULIDS[5])
        self.tick("lead-dev", fx.ULIDS[6])
        out = self.scan("apply")
        self.assertEqual([w["ulid"] for w in out["waiting"]], [fx.ULIDS[5]])
        self.assertEqual([a["ulid"] for a in out["applied"]], [fx.ULIDS[6]])   # the batch tick applied only the normal card
        self.tick_comment("lead-dev", {"user": "lead-login", "body": f"approve BRAND-WIDE {fx.ULIDS[5]}"})
        out = self.scan("apply")
        self.assertEqual([a["ulid"] for a in out["applied"]], [fx.ULIDS[5]])
        dec = self.show("bot/confirm-lead-dev", "decisions/D-DM-003.md")
        self.assertIn("brand_wide: true", dec)
        old = self.show("bot/confirm-lead-dev", "decisions/D-DM-001.md")
        self.assertIn("status: superseded", old)
        self.assertIn("superseded_by: D-DM-003", old)
        self.check_branch("bot/confirm-lead-dev")

    def tick_comment(self, decider, comment):
        p = self.pr_file(decider)
        pr = json.loads(p.read_text())
        pr["comments"].append(comment)
        p.write_text(json.dumps(pr))


class ApplyTests(ScanBase):
    def test_id_assignment_with_competing_open_pr(self):
        fx.commit(self.brain, {"decisions/D-DM-001.md": fx.decision("D-DM-001", "Seed decision")}, "seed")
        fx.regen(self.brain)
        self.add_card("claude/a", fx.ULIDS[0], "Cache product images on device")
        self.add_card("claude/b", fx.ULIDS[1], "Refunds go to wallet first", lane="business", decider="founder",
                      proposed_by="founder@m3")
        self.scan()
        self.tick("lead-dev", fx.ULIDS[0])
        self.tick("founder", fx.ULIDS[1])
        out = self.scan("apply")
        ids = sorted(a["id"] for a in out["applied"])
        self.assertEqual(ids, ["D-DM-002", "D-DM-003"])   # unique across both open confirm PRs
        for decider in ("lead-dev", "founder"):
            self.check_branch(f"bot/confirm-{decider}")
        branch_files = fx.git(self.brain, "ls-tree", "-r", "--name-only", "bot/confirm-founder")
        self.assertNotIn(fx.ULIDS[1], branch_files.split("decisions/")[0])   # card removed from inbox
        did = next(a["id"] for a in out["applied"] if a["ulid"] == fx.ULIDS[1])
        dec = self.show("bot/confirm-founder", f"decisions/{did}.md")
        self.assertIn("status: accepted", dec)
        self.assertIn(f"aliases: [{fx.ULIDS[1]}]", dec)
        self.assertIn("founder (PR review, demo-brain#", dec)
        self.assertIn(did, self.show("bot/confirm-founder", "decisions/index.md"))
        log = sorted((self.brain / "log").glob("*.md"))[0].name
        self.assertIn(f"{did} accepted: Refunds go to wallet first", self.show("bot/confirm-founder", f"log/{log}"))
        self.assertEqual(fx.git(self.brain, "rev-parse", "main"), fx.git(self.brain, "rev-parse", "main"))
        out = self.scan("apply")                            # running again changes nothing
        self.assertEqual(out["applied"], [])
        out = self.scan()
        self.assertIn(did, self.pr("founder")["body"].split("## Applied on this branch")[1])
        # a third card after the founder's PR is merged gets the next free number
        self.merge("founder")
        self.add_card("claude/c", fx.ULIDS[2], "Ship the rider app weekly")
        self.scan()
        self.tick("lead-dev", fx.ULIDS[2])
        out = self.scan("apply")
        self.assertEqual(out["applied"][0]["id"], "D-DM-004")

    def test_reject_logs_ulid_and_title_only_then_forgotten(self):
        self.add_card("claude/a", fx.ULIDS[0], "Drop the dark mode")
        self.scan()
        self.tick("lead-dev", fx.ULIDS[0], "reject")
        out = self.scan("apply")
        self.assertEqual(out["applied"], [{"repo": "demo-brain", "ulid": fx.ULIDS[0], "action": "rejected"}])
        log = sorted((self.brain / "log").glob("*.md"))[0].name
        line = [ln for ln in self.show("bot/confirm-lead-dev", f"log/{log}").splitlines() if fx.ULIDS[0] in ln][0]
        self.assertTrue(line.endswith(f"card {fx.ULIDS[0]} rejected: Drop the dark mode"))
        self.assertNotIn("decisions/D-", fx.git(self.brain, "diff", "--name-only", "main", "bot/confirm-lead-dev"))
        self.merge("lead-dev")
        out = self.scan()
        self.assertEqual(out["pending"], 0)
        self.assertIn({"dataset": "demo-sessions", "name": f"card-{fx.ULIDS[0]}", "why": "logged"}, out["forget"])

    def test_empty_night_no_pr_and_empty_pr_closed(self):
        out = self.scan()
        self.assertEqual(out["prs"], [])
        self.assertNotIn("bot/confirm", fx.git(self.brain, "branch"))
        self.add_card("claude/a", fx.ULIDS[0], "Temporary idea")
        self.scan()
        self.assertEqual(self.pr("lead-dev")["state"], "open")
        fx.git(self.brain, "branch", "-q", "-D", "claude/a")
        fx.git(self.brain, "update-ref", "-d", "refs/heads/bot/confirm-lead-dev")   # card gone everywhere
        out = self.scan()
        self.assertEqual(self.pr("lead-dev")["state"], "closed")
        self.assertEqual(out["prs"][0]["action"], "closed")

    def test_sla_moves_old_card_to_open_questions(self):
        self.add_card("claude/a", fx.ULIDS[0], "Decide the rider bonus rule", stamp="2026-12-05T0400Z")
        out = self.scan()
        self.assertEqual(out["open_moves"][0]["od"], "OD-1")
        open_md = self.show("bot/confirm-lead-dev", "decisions/open.md")
        self.assertIn(f"| OD-1 | Decide the rider bonus rule (card `{fx.ULIDS[0]}`", open_md)
        self.assertIn("| lead-dev |", open_md)
        self.assertNotIn("- [ ] accept", self.pr("lead-dev")["body"])
        self.assertEqual([s for s in out["sessions"] if s["kind"] == "card"], [])
        self.assertIn(f"card-{fx.ULIDS[0]}", [x["name"] for x in out["forget"]])
        out = self.scan()                                 # not moved twice
        self.assertEqual(out["open_moves"], [])
        self.check_branch("bot/confirm-lead-dev")

    def test_restricted_card_gets_project_id_and_stub(self):
        rb = fx.make_brain(self.ws.tmp, "restricted", "RB", self.ws.matrix)
        fx.commit(rb, {"schema/brain.manifest.yaml": (rb / "schema/brain.manifest.yaml").read_text() + "restricted: true\n",
                       **{str(p.relative_to(rb)): None for p in (rb / "wiki").rglob("*") if p.is_file()}}, "restricted")
        fx.regen(rb)
        self.ws.add({"name": "restricted-brain", "path": "restricted-brain", "kind": "restricted"})
        self.cfg = str(self.ws.config())
        fx.commit(self.brain, {"decisions/D-DM-001.md": fx.decision("D-DM-001", "Seed decision")}, "seed")
        fx.regen(self.brain)
        name, text = fx.card(fx.ULIDS[0], "Partner margin floor", access="leads", lane="business", decider="founder",
                             proposed_by="founder@m3")
        fx.commit(rb, {f"inbox/{name}": text}, "leads card", branch="claude/leads")
        self.add_card("claude/a", fx.ULIDS[1], "Partner payout on Mondays", lane="business", decider="founder",
                      proposed_by="founder@m3")
        out = self.scan()
        self.assertNotIn(fx.ULIDS[0], self.pr("founder")["body"])                 # never mixed into a normal PR
        self.assertIn(fx.ULIDS[0], self.pr("founder", "restricted-brain")["body"])
        self.assertNotIn(fx.ULIDS[0], json.dumps(out["sessions"]))               # restricted never in -sessions
        self.tick("founder", fx.ULIDS[0], repo="restricted-brain")
        self.tick("founder", fx.ULIDS[1])
        out = self.scan("apply")
        ids = {a["ulid"]: a["id"] for a in out["applied"]}
        self.assertEqual(len(set(ids.values())), 2)
        rid = ids[fx.ULIDS[0]]
        self.assertTrue(rid.startswith("D-DM-"))
        self.assertIn("Partner margin floor", self.show("bot/confirm-founder", f"decisions/{rid}.md", rb))
        stub = self.show("bot/confirm-founder", f"decisions/{rid}.md")
        self.assertIn("stub: true", stub)
        self.assertNotIn("margin", stub)
        self.check_branch("bot/confirm-founder")
        self.check_branch("bot/confirm-founder", rb)


class ScanTests(ScanBase):
    def test_conflict_with_brand_decision_is_held(self):
        fx.commit(self.brain, {
            "decisions/D-DM-001.md": fx.decision("D-DM-001", "Logo is the blue wordmark", lane="design", brand_wide="true"),
            "decisions/D-DM-002.md": fx.decision("D-DM-002", "Checkout uses one page", affects="[REF-3]"),
        }, "seed")
        fx.regen(self.brain)
        self.add_card("claude/a", fx.ULIDS[0], "Logo becomes a green wordmark", lane="design", supersedes=["D-DM-002"])
        self.add_card("claude/b", fx.ULIDS[1], "Checkout gets a second step", affects=["REF-3"])
        out = self.scan()
        body = self.pr("lead-dev")["body"]
        held = body.split("## Held: CONFLICT, not superseding")[1]
        self.assertIn(fx.ULIDS[0], held)
        self.assertIn("CONFLICT, not superseding D-DM-001", held)
        self.assertNotIn(f"accept `{fx.ULIDS[0]}`", body)
        self.assertIn("may reverse D-DM-002 (shares affects REF-3)", body)
        self.assertEqual(out["prs"][0]["held"], [fx.ULIDS[0]])
        p = self.pr_file("lead-dev")       # a hand-typed accept on a held card is refused by apply
        pr = json.loads(p.read_text())
        pr["body"] += f"\n- [x] accept `{fx.ULIDS[0]}`\n"
        p.write_text(json.dumps(pr))
        out = self.scan("apply")
        self.assertEqual(out["applied"], [])
        self.assertTrue(any("held" in w for w in out["warnings"]))

    def test_dedupe_offers_merge(self):
        self.add_card("claude/a", fx.ULIDS[0], "Refunds go to the wallet first")
        self.add_card("codex/b", fx.ULIDS[1], "Refunds go to wallet first", stamp="2026-12-16T0610Z")
        self.scan()
        self.assertIn(f"possible duplicate of `{fx.ULIDS[0]}`", self.pr("lead-dev")["body"])

    def test_routing_company_and_code_repo_cards(self):
        org = fx.make_brain(self.ws.tmp, "global", "ORG", self.ws.matrix)
        code = fx.make_code_repo(self.ws.tmp, "demo-app")
        self.ws.add({"name": "org-brain", "path": "global-brain", "kind": "org", "prefix": "ORG"})
        self.ws.add({"name": "demo-app", "path": "demo-app", "kind": "code", "brain": "demo-brain"})
        self.cfg = str(self.ws.config())
        self.add_card("claude/a", fx.ULIDS[0], "Company uses one invoice format", scope="company",
                      lane="business", decider="founder", proposed_by="founder@m3", project="global")
        self.add_card("claude/web", fx.ULIDS[1], "Use server components for the menu", repo=code, folder=".brain-inbox")
        self.scan()
        self.assertIn(fx.ULIDS[0], self.pr("founder", "org-brain")["body"])
        self.assertFalse(self.pr_file("founder").exists())
        self.assertIn(fx.ULIDS[1], self.pr("lead-dev")["body"])
        self.assertIn("demo-app@claude/web", self.pr("lead-dev")["body"])
        self.tick("founder", fx.ULIDS[0], repo="org-brain")
        out = self.scan("apply")
        self.assertEqual(out["applied"][0]["id"], "D-ORG-001")
        self.check_branch("bot/confirm-founder", org)

    def test_sessions_json_cards_and_standups(self):
        self.add_card("claude/a", fx.ULIDS[0], "Cache product images on device")
        standup = ("---\nkind: standup\nperson: intern-login\nrole: intern\nproject: demo\ndate: 2026-12-17\n---\n"
                   "## Done\nFixed the cart badge.\n\n## Next\nRider map pins.\n\n## Blocked\nNothing.\n")
        fx.commit(self.brain, {"standups/2026-12-17_intern-login.md": standup}, "standup", branch="brain/intern/standup",
                  person="intern")
        bad = standup.replace("Nothing.", "Call me on 9876543210")
        fx.commit(self.brain, {"inbox/standup-2026-12-17_other.md": bad}, "bad standup", branch="brain/intern/bad",
                  person="intern")
        out = self.scan()
        cards = [s for s in out["sessions"] if s["kind"] == "card"]
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]["text"].startswith(
            f"[PROPOSED card {fx.ULIDS[0]} · not a decision · tier T2 · proposed_by lead-dev · 2026-12-16]"))
        self.assertEqual(cards[0]["dataset"], "demo-sessions")
        self.assertIn("status:proposed", cards[0]["tags"])
        ups = [s for s in out["sessions"] if s["kind"] == "standup"]
        self.assertEqual(len(ups), 1)
        self.assertTrue(ups[0]["text"].startswith("[STANDUP intern-login · intern · 2026-12-17 · project:demo"))
        self.assertTrue(any(i.get("standup") == "inbox/standup-2026-12-17_other.md" for i in out["invalid"]))
        self.assertNotIn("9876543210", json.dumps(out))

    def test_dry_run_writes_nothing(self):
        self.add_card("claude/a", fx.ULIDS[0], "Cache product images on device")
        out = self.scan("run", NOW, "--dry-run")
        self.assertEqual(out["prs"][0]["action"], "opened")
        self.assertFalse(self.pr_file("lead-dev").exists())
        self.assertNotIn("bot/confirm", fx.git(self.brain, "branch"))


class OnlineScan(unittest.TestCase):
    """Online reads and writes go through ghapi with a fake transport; nothing reaches GitHub."""

    def setUp(self):
        self.ws = fx.Workspace()
        self.ws.add({"name": "demo-brain", "github": "proviyaa/demo-brain", "path": "nowhere", "prefix": "DM"})
        self.cfg = str(self.ws.config())
        os.environ["GITHUB_TOKEN"] = "read-token"
        os.environ["BRAIN_BOT_TOKEN"] = "bot-token"
        self.fake = fx.FakeTransport()
        name, text = fx.card(fx.ULIDS[0], "Cache product images on device")
        self.name = name
        b64 = base64.b64encode(text.encode()).decode()
        R = r"/repos/proviyaa/demo-brain"
        self.fake.add("GET", R + "/branches", [{"name": "main", "commit": {"sha": "a" * 40}},
                                               {"name": "claude/x", "commit": {"sha": "b" * 40}}])
        self.fake.add("GET", R + "/contents/inbox",
                      lambda p, b: [{"type": "file", "name": name, "path": f"inbox/{name}"}] if "b" * 40 in p else [])
        self.fake.add("GET", R + f"/contents/inbox/{name}", {"content": b64})
        self.fake.add("GET", R + "/pulls", [])
        self.fake.add("GET", R + "/git/ref/heads/bot/confirm-lead-dev", ({"message": "Not Found"}), 404)
        self.fake.add("GET", R + "/git/commits/" + "a" * 40, {"tree": {"sha": "t" * 40}})
        self.fake.add("POST", R + "/git/trees", {"sha": "u" * 40})
        self.fake.add("POST", R + "/git/commits", {"sha": "c" * 40})
        self.fake.add("POST", R + "/git/refs", {"ref": "refs/heads/bot/confirm-lead-dev"})
        self.fake.add("POST", R + "/pulls", {"number": 12, "head": {"ref": "bot/confirm-lead-dev"}, "body": ""})
        self.fake.add("POST", R + r"/pulls/12/requested_reviewers", {})
        ds.GitHub = lambda env: ghapi.GitHub(env, transport=self.fake, sleep=lambda s: None)

    def tearDown(self):
        ds.GitHub = ghapi.GitHub
        for k in ("GITHUB_TOKEN", "BRAIN_BOT_TOKEN"):
            os.environ.pop(k, None)
        self.ws.cleanup()

    def run_scan(self, *extra):
        out = self.ws.tmp / "scan.json"
        ds.main(["run", "--config", self.cfg, "--json", str(out), "--now", NOW, "--no-apply", *extra])
        return json.loads(out.read_text())

    def test_online_dry_run_reads_through_ghapi(self):
        out = self.run_scan("--dry-run")
        self.assertEqual(out["prs"][0]["action"], "opened")
        self.assertEqual(out["prs"][0]["cards"], [fx.ULIDS[0]])
        self.assertFalse([c for c in self.fake.calls if c[0] != "GET"])

    def test_online_opens_pr_on_bot_branch_only(self):
        out = self.run_scan()
        self.assertEqual(out["errors"], [])
        writes = [(m, p, b, h) for m, p, b, h in self.fake.calls if m != "GET"]
        tree = next(b for m, p, b, h in writes if p.endswith("/git/trees"))
        self.assertEqual([e["path"] for e in tree["tree"]], [f"inbox/{self.name}"])
        ref = next(b for m, p, b, h in writes if p.endswith("/git/refs"))
        self.assertEqual(ref["ref"], "refs/heads/bot/confirm-lead-dev")
        pull = next(b for m, p, b, h in writes if p.endswith("/pulls"))
        self.assertEqual((pull["head"], pull["base"]), ("bot/confirm-lead-dev", "main"))
        self.assertIn(f"accept `{fx.ULIDS[0]}`", pull["body"])
        self.assertTrue(all(h["Authorization"] == "Bearer bot-token" for _m, _p, _b, h in writes))
        self.assertFalse([p for _m, p, _b, _h in writes if "heads/main" in p])
        reviewers = next(b for m, p, b, h in writes if p.endswith("requested_reviewers"))
        self.assertEqual(reviewers, {"reviewers": ["lead-login"]})


class GhApiTests(unittest.TestCase):
    def setUp(self):
        os.environ["T_ENV"] = "secret-token-xyz"
        self.fake = fx.FakeTransport()
        self.sleeps = []
        self.gh = ghapi.GitHub("T_ENV", transport=self.fake, sleep=self.sleeps.append)

    def tearDown(self):
        os.environ.pop("T_ENV", None)

    def test_pagination_follows_link(self):
        page2 = "https://api.github.com/repos/o/r/branches?page=2"
        self.fake.add("GET", r"/repos/o/r/branches", lambda p, b: [{"name": "b"}] if "page=2" in p else [{"name": "a"}],
                      headers={})
        first = self.fake.routes[0]
        self.fake.routes[0] = (first[0], first[1], (200, {"link": f'<{page2}>; rel="next"'}, first[2][2]))
        calls = []
        orig = self.fake.__call__

        def transport(method, url, headers, body):
            calls.append(url)
            st, rh, data = orig(method, url, headers, body)
            return st, ({} if "page=2" in url else rh), data
        self.gh.transport = transport
        self.assertEqual([b["name"] for b in self.gh.list_branches("o/r")], ["a", "b"])
        self.assertEqual(len(calls), 2)

    def test_retries_5xx_and_secondary_rate_limit(self):
        answers = [(502, {}, b"bad gateway"), (403, {"retry-after": "3"}, b'{"message":"You have exceeded a secondary rate limit"}'),
                   (200, {}, b'{"ok": true}')]
        self.gh.transport = lambda *a: answers.pop(0)
        self.assertEqual(self.gh.get("/x"), {"ok": True})
        self.assertEqual(self.sleeps, [1.0, 3.0])

    def test_waits_for_primary_rate_limit_reset_not_exponential_backoff(self):
        # Primary rate limit: remaining=0, a reset epoch, but no Retry-After (GitHub never sends one for this
        # case). The wait must come from the reset time, not the 1s/2s/4s.. backoff used for plain 5xx/secondary.
        now = 1_000_000.0
        self.gh.now = lambda: now
        limited = (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now + 120))}, b'{"message": "API rate limit exceeded"}')
        answers = [limited, (200, {}, b'{"ok": true}')]
        self.gh.transport = lambda *a: answers.pop(0)
        self.assertEqual(self.gh.get("/x"), {"ok": True})
        self.assertEqual(self.sleeps, [120.0])

    def test_primary_rate_limit_wait_is_capped(self):
        # A reset nearly an hour away must not stall the whole nightly run: capped, then retried (and may
        # still fail - that is fine, it surfaces as a normal error rather than hanging the job).
        now = 1_000_000.0
        self.gh.now = lambda: now
        limited = (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now + 3600))}, b'{"message": "API rate limit exceeded"}')
        self.gh.transport = lambda *a: limited
        with self.assertRaises(ghapi.GitHubError):
            self.gh.get("/x")
        self.assertTrue(all(w == 300.0 for w in self.sleeps))
        self.assertEqual(len(self.sleeps), self.gh.retries)

    def test_errors_never_show_the_token(self):
        self.gh.transport = lambda *a: (401, {}, b'{"message": "Bad credentials secret-token-xyz"}')
        with self.assertRaises(ghapi.GitHubError) as cm:
            self.gh.get("/user")
        self.assertNotIn("secret-token-xyz", str(cm.exception))
        self.assertNotIn("secret-token-xyz", repr(self.gh))

    def test_bot_writes_only_bot_branches(self):
        with self.assertRaises(ValueError):
            self.gh.commit_files("o/r", "main", {"a.md": "x"}, "m", base_sha="a" * 40)
        with self.assertRaises(ValueError):
            self.gh.update_ref("o/r", "main", "a" * 40, force=True)

    def test_commit_files_skips_empty_tree_and_missing_deletes(self):
        posted = []
        self.fake.add("GET", r"/repos/o/r/git/ref/heads/bot/x$", lambda p, b: {"object": {"sha": "p" * 40}})
        self.fake.add("GET", r"/repos/o/r/git/commits/p+$", lambda p, b: {"tree": {"sha": "t" * 40}})
        self.fake.add("GET", r"/repos/o/r/contents/inbox/gone.md", lambda p, b: None, status=404)
        self.fake.add("POST", r"/repos/o/r/git/trees", lambda p, b: posted.append(b) or {"sha": "n" * 40})
        self.fake.add("POST", r"/repos/o/r/git/commits$", lambda p, b: posted.append(b) or {"sha": "c" * 40})
        self.fake.add("PATCH", r"/repos/o/r/git/refs/heads/bot/x", lambda p, b: {})
        self.assertEqual(self.gh.commit_files("o/r", "bot/x", {"inbox/gone.md": None}, "m"), "c" * 40)
        self.assertEqual(posted, [{"message": "m", "tree": "t" * 40, "parents": ["p" * 40]}])

    def test_missing_token_env_stops(self):
        with self.assertRaises(SystemExit):
            ghapi.GitHub("NO_SUCH_ENV_VAR_SET")


if __name__ == "__main__":
    unittest.main()
