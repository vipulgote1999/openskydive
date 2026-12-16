import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from openskydive.cli import main


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestCliControls(unittest.TestCase):
    def test_help_lists_new_controls(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
            main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        text = out.getvalue()
        self.assertIn("--mode", text)
        self.assertIn("--instant-commands", text)

    def test_instant_command_through_cli_skips_model(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--instruction", "scroll down 2"])
        self.assertEqual(code, 0)
        self.assertIn("instant — matched scroll without a model call", out)
        self.assertIn("executed scroll", out)
        self.assertIn("planned=1 executed=1", out)

    def test_no_instant_commands_uses_planner(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--no-instant-commands",
                            "--instruction", "scroll down 2"])
        self.assertEqual(code, 0)
        self.assertNotIn("instant matched", out)
        self.assertNotIn("instant —", out)
        self.assertIn("executed move", out)

    def test_mode_dry_run_previews_without_input(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--mode", "dry-run",
                            "--instruction",
                            "open editor, circle the save button and type hello"])
        self.assertEqual(code, 0)
        self.assertIn("(mode: dry-run", out)
        self.assertIn("dry-run open_app", out)
        self.assertIn("dry-run type", out)
        self.assertIn("dry_run=2", out)
        self.assertNotIn("executed open_app", out)
        self.assertNotIn("executed type", out)

    def test_mode_guide_refuses_acting_commands(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--mode", "guide",
                            "--instruction",
                            "open editor, circle the save button and type hello"])
        self.assertEqual(code, 0)
        self.assertIn("(mode: guide", out)
        self.assertIn("guide-refused open_app", out)
        self.assertIn("guide-refused type", out)
        self.assertNotIn("executed open_app", out)
        self.assertNotIn("executed type", out)

    def test_invalid_mode_is_argparse_error(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stderr(err):
            main(["--mode", "yolo", "--instruction", "click"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("invalid choice", err.getvalue())


if __name__ == "__main__":
    unittest.main()
