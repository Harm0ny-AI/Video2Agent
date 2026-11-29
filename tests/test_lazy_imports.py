import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LazyImportTests(unittest.TestCase):
    def test_read_cli_does_not_import_media_stack(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        code = (
            "import sys; import video2agent.cli; "
            "heavy=[n for n in ('numpy','PIL','requests','cv2','segno','faster_whisper','rapidocr','rapidocr_onnxruntime') if n in sys.modules]; "
            "print(','.join(heavy))"
        )
        out = subprocess.check_output([sys.executable, "-c", code], env=env, text=True)
        self.assertEqual(out.strip(), "", out)

    def test_lightweight_commands_do_not_load_optional_stacks(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        code = """
import sys
from video2agent.cli import main
try:
    main(sys.argv[1:])
except SystemExit as exc:
    assert exc.code == 0
assert not {'cv2', 'segno', 'numpy', 'PIL', 'faster_whisper'}.intersection(sys.modules)
"""
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--help",), ("--version",), ("list", "--home", tmp, "--json"), ("jobs", "--home", tmp, "--json")):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, "-c", code, *args], env=env, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
