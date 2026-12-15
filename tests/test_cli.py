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
