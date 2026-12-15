import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from openskydive.cli import main


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestCli(unittest.TestCase):
    def test_demo_exit_zero(self):
        code, out, _ = run(["--demo"])
        self.assertEqual(code, 0)
        self.assertIn("DEMO OK", out)

    def test_single_instruction_synthetic_mock(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)

    def test_x11_without_display_is_clear_error(self):
        import os
        saved = os.environ.pop("DISPLAY", None)
        try:
            code, _, err = run(["--display-backend", "x11", "--backend", "mock",
                                "--instruction", "click at 1,1"])
            self.assertEqual(code, 2)
            self.assertIn("DISPLAY", err)
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_voice_flag_uses_real_stt_subprocess(self):
        import os
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "stt.py")
            with open(script, "w") as fh:
                fh.write("print('click at 42,77')\n")
            saved = os.environ.get("OPENSKYDIVE_STT_CMD")
            os.environ["OPENSKYDIVE_STT_CMD"] = f"{sys.executable} {script}"
            try:
                code, out, _ = run(["--voice", "--display-backend", "synthetic",
                                    "--backend", "mock"])
            finally:
                if saved is None:
                    os.environ.pop("OPENSKYDIVE_STT_CMD", None)
                else:
                    os.environ["OPENSKYDIVE_STT_CMD"] = saved
        self.assertEqual(code, 0)
        self.assertIn("[voice] click at 42,77", out)
        self.assertIn("executed click", out)

    def test_events_json_opt_in_writes_text_records_only(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            code, out, _ = run(["--display-backend", "synthetic",
                                "--backend", "mock", "--events-json", path,
                                "--instruction", "click at 42,77"])
            self.assertEqual(code, 0)
            text = open(path).read()
            records = [json.loads(line) for line in text.splitlines() if line]
            self.assertTrue(any(r["kind"] == "executed" for r in records))
            self.assertNotIn("pixels", text)
            self.assertNotIn("/9j/", text)  # no base64 image data

    def test_openai_backend_without_key_is_clear_error(self):
        import os
        saved = os.environ.pop("OPENAI_API_KEY", None)
        try:
            code, _, err = run(["--backend", "openai-compatible",
                                "--instruction", "click"])
            self.assertEqual(code, 2)
            self.assertIn("OPENAI_API_KEY", err)
        finally:
            if saved is not None:
                os.environ["OPENAI_API_KEY"] = saved


if __name__ == "__main__":
    unittest.main()
