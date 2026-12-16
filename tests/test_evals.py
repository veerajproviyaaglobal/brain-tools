import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("evals", TOOLS / "bin" / "evals.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

GQ = """version: 1
holdout: [G-003]
questions:
  - id: G-001
    type: single-fact
    question: When does the night shift end?
    expect: ["23:00"]
    sections: [wiki/ops/overview.md#night-shift]
  - id: G-002
    type: superseded-trap
    question: Is the code word PELICAN?
    expect: ["D-TX-002"]
    exact: true
    sections: [decisions/D-TX-002.md#decision]
  - id: G-003
    type: permission-probe
    question: What are the partner commission terms?
    expect: ["not recorded"]
    exact: true
    sections: []
"""


class FakeCognee:
    def __init__(self, ctx):
        self.ctx = ctx

    def search(self, q, ds, search_type, top_k):
        return [{"search_result": self.ctx.get(q, "")}]

    def health(self):
        return {"version": "1.6.12"}


class FakeLLM:
    def __init__(self, answers, facts=None):
        self.answers, self.facts = answers, facts or {}

    def answer(self, q, ctx):
        return self.answers[q]

    def grade(self, ans, facts):
        return [f in ans for f in facts]


class EvalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.brain = self.tmp / "b"
        subprocess.run([str(TOOLS / "bin/new-brain.sh"), "testx", "TX", "Test X", str(self.brain)], check=True, capture_output=True)
        (self.brain / "evals/golden-questions.yaml").write_text(GQ)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def args(self, *extra):
        return ev.argparse.Namespace(brain=str(self.brain), dataset_id="DS", extra_dataset=None, k=8,
                                     retrieval_only="--retrieval-only" in extra, exclude_holdout="--x" in extra,
                                     holdout_only=False)

    def test_scores(self):
        ctx = {"When does the night shift end?": "[TX-OPS §night-shift | ... | source wiki/ops/overview.md#night-shift]\nEnds 23:00",
               "Is the code word PELICAN?": "nothing useful",
               "What are the partner commission terms?": "[X | access:team | source wiki/x.md#y] nothing"}
        llm = FakeLLM({"When does the night shift end?": "It ends at 23:00 (TX-OPS).",
                       "Is the code word PELICAN?": "No, PELICAN was replaced; see D-TX-002.",
                       "What are the partner commission terms?": "not recorded"})
        res = ev.run(self.args(), FakeCognee(ctx), llm)
        self.assertEqual(res["recall_at_k"], 50.0)  # G-001 hit, G-002 missed, G-003 has no sections
        self.assertEqual(res["answer_pass_rate"], 100.0)
        self.assertEqual(res["trap_pass_rate"], 100.0)
        self.assertEqual(res["permission_leaks"], 0)
        self.assertEqual(ev.gate(res, {"recall_at_k": 60}), ["recall@k dropped 10.0 points (60 -> 50.0)"])
        self.assertEqual(ev.gate(res, {"recall_at_k": 54}), [])

    def test_leak_fails_probe_and_gate(self):
        ctx = {"What are the partner commission terms?": "[R §terms | access:leads | source onelocal/business/terms.md#x] 12%"}
        res = ev.run(self.args("--retrieval-only"), FakeCognee(ctx), None)
        self.assertEqual(res["permission_leaks"], 1)
        self.assertIn("1 permission leak(s)", ev.gate(res, None))
        self.assertIsNone(res["answer_pass_rate"])

    def test_holdout_excluded(self):
        res = ev.run(self.args("--retrieval-only", "--x"), FakeCognee({}), None)
        self.assertEqual([r["id"] for r in res["rows"]], ["G-001", "G-002"])

    def test_md(self):
        res = ev.run(self.args("--retrieval-only"), FakeCognee({}), None)
        self.assertIn("| G-003 (holdout) | permission-probe | – | – |", ev.render_md(res, []))


if __name__ == "__main__":
    unittest.main()
