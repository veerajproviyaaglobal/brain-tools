import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("sessions_sync", TOOLS / "bin" / "sessions-sync.py")
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)


class Fake:
    def __init__(self, items):
        self.items = {k: list(v) for k, v in items.items()}
        self.calls = []

    def data(self, ds):
        return list(self.items.get(ds, []))

    def add(self, ds, files, node_set):
        self.calls.append(("add", ds, [f[0] for f in files]))
        for n, t in files:
            self.items.setdefault(ds, []).append({"id": f"new-{n}", "name": n[:-3], "contentHash": hashlib.md5(t.encode()).hexdigest()})

    def cognify(self, ds):
        self.calls.append(("cognify", ds))

    def wait(self, ds):
        return "DONE"

    def forget_item(self, ds, did):
        self.calls.append(("forget", ds, did))
        self.items[ds] = [x for x in self.items[ds] if x["id"] != did]


def h(t):
    return hashlib.md5(t.encode()).hexdigest()


class SessionsSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "ds.json").write_text(json.dumps({"projects": {"onelocal": {"sessions": "U-OL"}, "pramana": {"sessions": "TODO-x"}}}))

    def go(self, scan, fake, *extra):
        (self.tmp / "scan.json").write_text(json.dumps(scan))
        ss._client = lambda a: fake
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ss.main(["--scan", str(self.tmp / "scan.json"), "--datasets", str(self.tmp / "ds.json"),
                            "--today", "2026-12-16T12:00:00+05:30", *extra])
        return code, buf.getvalue()

    def test_add_new_keep_same_forget_closed_and_old(self):
        fake = Fake({"U-OL": [
            {"id": "a", "name": "card-01AAA", "contentHash": h("same")},
            {"id": "b", "name": "card-01BBB", "contentHash": h("old text")},
            {"id": "c", "name": "card-01CCC", "contentHash": h("x")},          # no longer pending
            {"id": "d", "name": "standup-onelocal-2026-10-01-asha", "contentHash": h("y")},  # > 60 days
            {"id": "e", "name": "standup-onelocal-2026-12-10-asha", "contentHash": h("z")},
            {"id": "f", "name": "sync-wiki__x", "contentHash": h("q")},        # not ours: never touched
        ]})
        scan = {"sessions": [
            {"dataset": "onelocal-sessions", "name": "card-01AAA", "text": "same"},
            {"dataset": "onelocal-sessions", "name": "card-01BBB", "text": "new text"},
            {"dataset": "onelocal-sessions", "name": "card-01DDD", "text": "brand new"},
        ], "forget": []}
        code, out = self.go(scan, fake)
        self.assertEqual(code, 0, out)
        forgot = {c[2] for c in fake.calls if c[0] == "forget"}
        self.assertEqual(forgot, {"b", "c", "d"})
        added = [n for c in fake.calls if c[0] == "add" for n in c[2]]
        self.assertEqual(sorted(added), ["card-01BBB.md", "card-01DDD.md"])
        kinds = [c[0] for c in fake.calls]
        self.assertLess(kinds.index("cognify"), kinds.index("forget"))
        self.assertIn("f", {x["id"] for x in fake.items["U-OL"]})

    def test_placeholder_uuid_fails(self):
        code, out = self.go({"sessions": [{"dataset": "pramana-sessions", "name": "card-1", "text": "t"}]}, Fake({}))
        self.assertEqual(code, 1)
        self.assertIn("no dataset UUID", out)

    def test_org_cards_skipped_not_failed(self):
        fake = Fake({})
        code, out = self.go({"sessions": [{"dataset": "global-sessions", "name": "card-1", "text": "t"},
                                          {"dataset": "onelocal-sessions", "name": "card-2", "text": "u"}]}, fake)
        self.assertEqual(code, 0)
        self.assertIn("skipped global-sessions", out)
        self.assertEqual([c for c in fake.calls if c[0] == "add"], [("add", "U-OL", ["card-2.md"])])

    def test_restricted_refused(self):
        with self.assertRaises(ss.SyncError):
            ss.plan({"sessions": [{"dataset": "proviyaa-restricted", "name": "card-1", "text": "t"}]}, {}, None)

    def test_cap_and_dry_run(self):
        fake = Fake({"U-OL": [{"id": str(i), "name": f"card-{i}", "contentHash": "h"} for i in range(60)]})
        scan = {"sessions": [], "forget": [{"dataset": "onelocal-sessions", "name": "card-0"}]}
        code, out = self.go(scan, fake)
        self.assertEqual(code, 1)
        self.assertIn("safety cap", out)
        code, out = self.go(scan, fake, "--allow-big", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [])
        self.assertIn("forget 60 (dry run)", out)


if __name__ == "__main__":
    unittest.main()
