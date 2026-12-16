import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
spec = importlib.util.spec_from_file_location("rproof", BIN / "rebuild-proof.py")
rp = importlib.util.module_from_spec(spec)
sys.modules["rproof"] = rp
spec.loader.exec_module(rp)


class RebuildProofTests(unittest.TestCase):
    def test_archive_excluded_by_glob(self):
        d = Path(tempfile.mkdtemp())
        (d / "raw/archive/old").mkdir(parents=True)
        (d / "wiki").mkdir()
        (d / "raw/archive/old/x.md").write_text("ARCHIVED-ONLY-LINE should not count\n")
        (d / "wiki/p.md").write_text("LIVE-LINE counts\n")
        both = "".join(rp.corpus([d]))
        kept = "".join(rp.corpus([d], ["raw/archive/**"]))
        self.assertIn("ARCHIVED-ONLY-LINE", both)
        self.assertNotIn("ARCHIVED-ONLY-LINE", kept)
        self.assertIn("LIVE-LINE", kept)


if __name__ == "__main__":
    unittest.main()
