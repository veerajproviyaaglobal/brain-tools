import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ad", TOOLS / "bin" / "access-diff.py")
ad = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ad)

MATRIX = """
roles:
  lead-dev: { github: [lead] }
  intern: { github: [int1] }
bots: { github: [brainbot] }
repos:
  o/org-brain: { write: [lead-dev], read: [intern] }
cognee:
  proviyaa-org: { view: [lead-dev], write: [brain-sync-org] }
"""


class FakeGH:
    def paged(self, path, params=None):
        return [{"login": "lead"}, {"login": "int1"}, {"login": "stranger"}]


class FakeCognee:
    def _call(self, method, path, payload=None):
        if path == "/api/v1/agents/list":
            return [{"id": "a1", "name": "brain-sync-org"}]
        return [{"id": "u-org"}, {"id": "u-restricted"}]


class AccessDiffTests(unittest.TestCase):
    def test_extras_found(self):
        d = Path(tempfile.mkdtemp())
        (d / "m.yaml").write_text(MATRIX)
        (d / "ds.json").write_text(json.dumps({"org": "u-org", "restricted": "u-restricted", "projects": {}}))
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ad.main(["--matrix", str(d / "m.yaml"), "--datasets", str(d / "ds.json"), "--json", str(d / "o.json")],
                           gh=FakeGH(), cognee=FakeCognee())
        out = json.loads((d / "o.json").read_text())
        self.assertEqual(code, 1)
        self.assertIn({"where": "o/org-brain", "extra": "stranger"}, out)
        self.assertIn({"where": "cognee", "agent": "brain-sync-org", "extra": "proviyaa-restricted"}, out)
        self.assertFalse(any(r.get("extra") == "proviyaa-org" for r in out))


if __name__ == "__main__":
    unittest.main()
