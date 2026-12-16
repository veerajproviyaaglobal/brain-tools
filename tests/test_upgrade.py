import importlib.util
import io
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("up", TOOLS / "bin" / "brain-upgrade.py")
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)


class UpgradeTests(unittest.TestCase):
    def test_runs_newer_migrations_once(self):
        tmp = Path(tempfile.mkdtemp())
        b = tmp / "b"
        subprocess.run([str(TOOLS / "bin/new-brain.sh"), "testx", "TX", "Test X", str(b)], check=True, capture_output=True)
        mig = tmp / "mig"
        mig.mkdir()
        (mig / "v1_1.py").write_text("def apply(root):\n    (root/'raw/notes').mkdir(exist_ok=True)\n    (root/'raw/notes/.gitkeep').touch()\n    return ['raw/notes added']\n")
        (mig / "v2_0.py").write_text("def apply(root):\n    raise SystemExit('must not run')\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = up.main(["--root", str(b), "--to", "1.1"], mig_dir=mig)
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("raw/notes added", buf.getvalue())
        self.assertIn("template_version: 1.1", (b / "schema/brain.manifest.yaml").read_text())
        buf = io.StringIO()
        with redirect_stdout(buf):
            up.main(["--root", str(b), "--to", "1.1"], mig_dir=mig)
        self.assertIn("up to date", buf.getvalue())
        shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
