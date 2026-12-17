import argparse
import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from openskydive.cli import build_session, main
from openskydive.verify import HeuristicVerifier, OpenAICompatibleVerifier


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with patch.dict(os.environ, {"OPENSKYDIVE_NO_OPENCODE_AUTH": "1"}):
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    return code, out.getvalue(), err.getvalue()


def build_args(**overrides):
    values = dict(
        display_backend="synthetic", backend="mock", overlay="headless",
        idle_unload_s=None, decider=None, verify=None,
        max_re_verifications=2, model=None, base_url=None,
        auto_confirm_risky=False, cursor_speed=1.0, retain_frames=False,
        output_dir="frames", takeover_timeout=None, max_seconds=None,
        announce=False, fps=None, provider_timeout_s=None, tier="default",
        mode="drive", instant_commands=True, gui=False, gui_backend="web",
        stream_frames=8, usage_limit_s=None, interruptible_plans=True,
    )
    values.update(overrides)
    return argparse.Namespace(**values)


class _FakeSession:
    def __init__(self, *args, **kwargs):
        self.config = kwargs["config"]
        self.args = args
        self.kwargs = kwargs

    def stop(self):
        pass


def build_from_args(**overrides):
    with patch.dict(os.environ, {"OPENSKYDIVE_NO_OPENCODE_AUTH": "1"}):
        with patch("openskydive.cli.AgentSession", _FakeSession):
            session, _speech_input, notices = build_session(build_args(**overrides))
    return session, notices


def clean_verify_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENSKYDIVE_VERIFIER", "OPENSKYDIVE_DECIDER",
                        "OPENSKYDIVE_OLLAYA_MODEL")}
    env.update(extra)
    return patch.dict(os.environ, env, clear=True)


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

    def test_decider_openai_compatible_with_model_suffix(self):
        env = {"OPENAI_API_KEY": "sk-dummy-test-key-not-real"}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("OPENSKYDIVE_DECIDER", None)
            code, out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--decider", "openai-compatible:gpt-4o-mini",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 0, err)
        self.assertIn("decider: openai-compatible:gpt-4o-mini", out)
        self.assertIn("executed click", out)

    def test_decider_empty_and_whitespace_fail_clear(self):
        for value in ("", "   ", "\t "):
            with self.subTest(flag=value):
                with clean_verify_env():
                    code, _out, err = run([
                        "--display-backend", "synthetic", "--backend", "mock",
                        "--decider", value,
                        "--instruction", "click at 42,77",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("decider spec must not be empty", err)
                self.assertNotIn("Traceback", err)
            with self.subTest(env=value):
                with clean_verify_env(OPENSKYDIVE_DECIDER=value):
                    code, _out, err = run([
                        "--display-backend", "synthetic", "--backend", "mock",
                        "--instruction", "click at 42,77",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("decider spec must not be empty", err)
                self.assertNotIn("Traceback", err)

    def test_decider_flag_env_precedence_and_whitespace(self):
        with clean_verify_env(OPENSKYDIVE_DECIDER="local"):
            session, notices = build_from_args()
        self.assertIsNotNone(session.config.decider)
        self.assertIn("decider: local", notices)
        for flag in ("off", "  OFF  "):
            with self.subTest(flag=flag):
                with clean_verify_env(OPENSKYDIVE_DECIDER="local"):
                    session, notices = build_from_args(decider=flag)
                self.assertIsNone(session.config.decider)
                self.assertFalse(any(n.startswith("decider:") for n in notices))
        with clean_verify_env(OPENSKYDIVE_DECIDER="off"):
            session, notices = build_from_args(decider="  local  ")
        self.assertIsNotNone(session.config.decider)
        self.assertIn("decider: local", notices)

    def test_decider_empty_model_suffix_exits_2(self):
        for spec in ("openai-compatible:", "openai-compatible:   ",
                     "OpenAI-Compatible:"):
            with self.subTest(spec=spec):
                with clean_verify_env():
                    code, _out, err = run([
                        "--display-backend", "synthetic", "--backend", "mock",
                        "--decider", spec,
                        "--instruction", "click at 42,77",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("decider model after ':' must not be empty", err)
                self.assertNotIn("Traceback", err)

    def test_help_lists_ollaya_decider(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
            main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        compact = "".join(out.getvalue().split())
        self.assertIn(
            "off|local|openai-compatible[:model]|ollaya[:model]", compact
        )

    def test_decider_ollaya_explicit_sets_notice_and_backend(self):
        with clean_verify_env():
            code, out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--decider", "ollaya:laya:multilingual",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 0, err)
        self.assertIn("(decider: ollaya:laya:multilingual)", out)
        self.assertIn("executed click", out)

    def test_decider_ollaya_default_model_notice(self):
        with clean_verify_env():
            session, notices = build_from_args(decider="ollaya")
        self.assertIsNotNone(session.config.decider)
        self.assertEqual(session.config.decider.backend, "ollaya:laya:multilingual")
        self.assertIn("decider: ollaya:laya:multilingual", notices)

        with clean_verify_env(OPENSKYDIVE_OLLAYA_MODEL="decima:small"):
            session, notices = build_from_args(decider="ollaya")
        self.assertEqual(session.config.decider.backend, "ollaya:decima:small")
        self.assertIn("decider: ollaya:decima:small", notices)

        with clean_verify_env(OPENSKYDIVE_OLLAYA_MODEL="decima:small"):
            session, notices = build_from_args(decider="ollaya:laya:multilingual")
        self.assertEqual(session.config.decider.backend, "ollaya:laya:multilingual")

    def test_decider_env_ollaya_model(self):
        with clean_verify_env(OPENSKYDIVE_DECIDER="ollaya:decima:small"):
            session, notices = build_from_args()
        self.assertEqual(session.config.decider.backend, "ollaya:decima:small")
        self.assertIn("decider: ollaya:decima:small", notices)

        with clean_verify_env(OPENSKYDIVE_DECIDER="ollaya"):
            session, notices = build_from_args()
        self.assertEqual(session.config.decider.backend, "ollaya:laya:multilingual")
        self.assertIn("decider: ollaya:laya:multilingual", notices)

    def test_decider_ollaya_empty_model_suffix_exits_2(self):
        for spec in ("ollaya:", "ollaya:   ", "Ollaya:"):
            with self.subTest(spec=spec):
                with clean_verify_env():
                    code, _out, err = run([
                        "--display-backend", "synthetic", "--backend", "mock",
                        "--decider", spec,
                        "--instruction", "click at 42,77",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("decider model after ':' must not be empty", err)
                self.assertNotIn("Traceback", err)

    def test_invalid_decider_spec_exits_2_with_clear_error(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENSKYDIVE_DECIDER", None)
            code, _out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--decider", "bogus",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 2)
        self.assertIn("unknown decider spec", err)
        self.assertIn("bogus", err)

    def test_verify_heuristic_sets_config_and_notice(self):
        with clean_verify_env():
            session, notices = build_from_args(verify="heuristic")
        self.assertIsInstance(session.config.verifier, HeuristicVerifier)
        self.assertIn("verifier: heuristic", notices)

    def test_max_steps_flag_overrides_default(self):
        with clean_verify_env():
            session, _ = build_from_args(verify="off", max_steps=42)
        self.assertEqual(session.config.max_steps, 42)

    def test_max_re_verifications_explicit_zero(self):
        with clean_verify_env():
            session, _ = build_from_args(
                verify="off", max_re_verifications=0)
        self.assertEqual(session.config.max_re_verifications, 0)

    def test_negative_max_re_verifications_clamps_to_zero(self):
        with clean_verify_env():
            session, _ = build_from_args(
                verify="off", max_re_verifications=-5)
        self.assertEqual(session.config.max_re_verifications, 0)

    def test_verify_env_openai_compatible_with_model(self):
        with clean_verify_env(
                OPENSKYDIVE_VERIFIER="openai-compatible:m1",
                OPENAI_API_KEY="sk-dummy-test-key-not-real"):
            session, notices = build_from_args()
        verifier = session.config.verifier
        self.assertIsInstance(verifier, OpenAICompatibleVerifier)
        self.assertEqual(verifier.model, "m1")
        self.assertEqual(verifier.backend, "openai-compatible:m1")
        self.assertIn("verifier: openai-compatible:m1", notices)

    def test_verify_off_and_default_disable_verifier(self):
        with clean_verify_env():
            session, notices = build_from_args()
        self.assertIsNone(session.config.verifier)
        self.assertFalse(any(n.startswith("verifier:") for n in notices))
        self.assertEqual(session.config.max_re_verifications, 2)
        with clean_verify_env():
            session, _ = build_from_args(verify="off")
        self.assertIsNone(session.config.verifier)

    def test_invalid_verify_exits_2_with_clear_error(self):
        with clean_verify_env():
            code, _out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--verify", "bogus",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 2)
        self.assertIn("unknown verifier spec", err)
        self.assertIn("bogus", err)
        self.assertNotIn("Traceback", err)

    def test_empty_verify_exits_2_with_clear_error(self):
        with clean_verify_env():
            code, _out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--verify", "",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 2)
        self.assertIn("verifier spec must not be empty", err)
        self.assertNotIn("Traceback", err)

    def test_verify_env_empty_or_whitespace_fails_clear(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with clean_verify_env(OPENSKYDIVE_VERIFIER=value):
                    code, _out, err = run([
                        "--display-backend", "synthetic", "--backend", "mock",
                        "--instruction", "click at 42,77",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("verifier spec must not be empty", err)
                self.assertNotIn("Traceback", err)
                with clean_verify_env(OPENSKYDIVE_VERIFIER=value):
                    with self.assertRaises(ValueError) as ctx:
                        build_from_args()
                self.assertIn("verifier spec must not be empty", str(ctx.exception))

    def test_verify_flag_off_overrides_env_with_whitespace(self):
        for flag in ("off", "  OFF  "):
            with self.subTest(flag=flag):
                with clean_verify_env(OPENSKYDIVE_VERIFIER="heuristic"):
                    session, notices = build_from_args(verify=flag)
                self.assertIsNone(session.config.verifier)
                self.assertFalse(any(n.startswith("verifier:") for n in notices))
        with clean_verify_env(OPENSKYDIVE_VERIFIER="  heuristic  "):
            session, notices = build_from_args()
        self.assertIsInstance(session.config.verifier, HeuristicVerifier)
        self.assertIn("verifier: heuristic", notices)

    def test_openai_verifier_missing_api_key_exits_2(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENSKYDIVE_VERIFIER", None)
            os.environ.pop("OPENAI_API_KEY", None)
            code, _out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--verify", "openai-compatible",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 2)
        self.assertIn("OPENAI_API_KEY is not set", err)
        self.assertNotIn("Traceback", err)

    def test_headless_run_with_heuristic_verifier(self):
        with clean_verify_env():
            code, out, err = run([
                "--display-backend", "synthetic", "--backend", "mock",
                "--verify", "heuristic",
                "--max-re-verifications", "0",
                "--instruction", "click at 42,77",
            ])
        self.assertEqual(code, 0, err)
        self.assertIn("(verifier: heuristic)", out)
        self.assertIn("not visually confirmed", out.lower())


if __name__ == "__main__":
    unittest.main()
