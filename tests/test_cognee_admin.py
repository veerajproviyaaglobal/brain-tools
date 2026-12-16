import importlib.util
import io
import json
import os
import re
import shutil
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("adm", TOOLS / "bin" / "cognee-admin-setup.py")
adm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adm)

SECRET = "sk-agentkey-" + "Q" * 24


@unittest.skipUnless((TOOLS.parent / "org-brain").is_dir(), "needs org-brain next to brain-tools (the lead's workspace)")
class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.org = Path(shutil.copytree(TOOLS.parent / "org-brain", self.tmp / "org", ignore=shutil.ignore_patterns(".git")))
        ds = self.org / "datasets.json"  # the real file holds live UUIDs now; the test starts from placeholders
        ds.write_text(re.sub(r'"[0-9a-f]{8}-[0-9a-f-]{27}"', '"TODO"', ds.read_text()))
        self.calls = []
        self.gh_log = self.tmp / "gh.log"
        gh = self.tmp / "gh"
        gh.write_text(f"#!/bin/sh\necho \"$@\" >> {self.gh_log}\ncat > /dev/null\n")
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.gh = str(gh)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def transport(self, method, url, headers, body):
        path = url.split("example", 1)[1]
        self.calls.append((method, path))
        if path == "/api/v1/datasets/":
            name = json.loads(body)["name"]
            return 200, json.dumps({"id": f"uuid-{name}", "name": name}).encode()
        if path == "/api/v1/ontologies":
            return 200, b"{}"
        if path == "/api/v1/agents/list":
            return 200, b"[]"
        if path.startswith("/api/v1/agents/create"):
            n = path.split("name=")[1]
            return 200, json.dumps({"agentId": f"agent-{n}", "agentEmail": "x", "agentApiKey": SECRET}).encode()
        return 200, b"{}"

    def test_plan_changes_nothing_and_apply_never_prints_keys(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(adm.main(["--org-brain", str(self.org), "--runner", "o/brain-runner"]), 0)
        self.assertIn("brain-sync-onelocal: read on onelocal-brain", buf.getvalue())
        self.assertIn("TODO", (self.org / "datasets.json").read_text())
        c = adm.Cognee(base_url="https://example", transport=self.transport)
        buf = io.StringIO()
        with redirect_stdout(buf):
            adm.apply(c, self.org, "o/brain-runner", adm.load_yaml(self.org / "access-matrix.yaml"), self.tmp / "keys", gh=self.gh)
        out = buf.getvalue()
        self.assertNotIn(SECRET, out)
        reg = json.loads((self.org / "datasets.json").read_text())
        self.assertEqual(reg["projects"]["onelocal"]["brain"], "uuid-onelocal-brain")
        log = self.gh_log.read_text()
        self.assertIn("secret set COGNEE_KEY_BRAIN_SYNC_ONELOCAL --repo o/brain-runner", log)
        self.assertNotIn("CLOUD_READONLY", log)
        key_file = self.tmp / "keys/cloud-readonly.key"
        self.assertEqual(oct(key_file.stat().st_mode & 0o777), "0o600")
        grants = [p for m, p in self.calls if p.startswith("/api/v1/permissions/")]
        self.assertIn("/api/v1/permissions/datasets/agent-restricted-sync?permission_name=delete", grants)
        self.assertFalse(any("agent-cloud-readonly?permission_name=write" in g for g in grants))


if __name__ == "__main__":
    unittest.main()
