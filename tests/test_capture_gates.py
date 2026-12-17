import os
import unittest
from unittest.mock import patch

from openskydive.capture_gates import (
    CaptureGateError, FrameHoldGate, normalize_exclude_apps,
    validate_display_selection, validate_exclusions,
)


class TestFrameHoldGate(unittest.TestCase):
    def test_hold_refuses_frames_and_commands_until_released(self):
        g = FrameHoldGate()
        self.assertEqual(g.generation, 1)
        accepted, gen1 = g.frame()
        self.assertTrue(accepted)
        token = g.dispatch_token()
        self.assertTrue(g.dispatch_allowed(token))
        g.hold()
        self.assertTrue(g.held)
        self.assertEqual(g.hold_generation, 1)
        self.assertFalse(g.frame()[0])
        self.assertFalse(g.frame(gen1)[0])
        self.assertFalse(g.dispatch_allowed(token))
        self.assertEqual(g.held_count, 1)
        # Repeated hold keeps same generation.
        self.assertEqual(g.hold(), 1)
        self.assertEqual(g.held_count, 1)

    def test_release_bumps_generation_and_stales_old_frames_and_tokens(self):
        g = FrameHoldGate()
        accepted, pre_gen = g.frame()
        pre_token = g.dispatch_token()
        g.hold()
        new_gen = g.release()
        self.assertFalse(g.held)
        self.assertEqual(new_gen, pre_gen + 1)
        # Pre-hold frame generation never becomes valid merely because the
        # hold cleared.
        self.assertFalse(g.frame(pre_gen)[0])
        self.assertFalse(g.dispatch_allowed(pre_token))
        accepted, gen = g.frame()
        self.assertTrue(accepted)
        self.assertEqual(gen, new_gen)
        self.assertTrue(g.frame(new_gen)[0])
        self.assertFalse(g.frame(pre_gen)[0])
        self.assertTrue(g.dispatch_allowed(g.dispatch_token()))

    def test_second_hold_during_recovery_refuses_recorded_token(self):
        g = FrameHoldGate()
        token = g.dispatch_token()
        g.hold(); g.release()
        g.hold()
        self.assertFalse(g.dispatch_allowed(token))
        g.release()
        self.assertFalse(g.dispatch_allowed(token))


class TestExclusionsAndDisplayGates(unittest.TestCase):
    def test_exclusions_refused_fail_closed(self):
        self.assertEqual(validate_exclusions("x11", []), [])
        self.assertEqual(normalize_exclude_apps([" Mail ", "Mail", "Slack"]),
                         ["Mail", "Slack"])
        with self.assertRaises(CaptureGateError) as cm:
            validate_exclusions("x11", ["SecretApp"])
        self.assertIn("SecretApp", str(cm.exception))
        self.assertIn("refusing", str(cm.exception))
        with self.assertRaises(CaptureGateError):
            normalize_exclude_apps(["   "])
        with self.assertRaises(CaptureGateError):
            normalize_exclude_apps(["x" * 121])

    def test_display_selection_primary_and_invalid(self):
        self.assertEqual(validate_display_selection(None, "x11"), 0)
        self.assertEqual(validate_display_selection(0, "x11"), 0)
        with self.assertRaises(CaptureGateError):
            validate_display_selection(-1, "x11")
        with self.assertRaises(CaptureGateError):
            validate_display_selection(True, "x11")
        with patch("openskydive.capture_gates._available_display_count",
                   return_value=1):
            with self.assertRaises(CaptureGateError) as cm:
                validate_display_selection(2, "x11")
            self.assertIn("does not exist", str(cm.exception))
        with patch("openskydive.capture_gates._available_display_count",
                   return_value=3):
            with self.assertRaises(CaptureGateError) as cm:
                validate_display_selection(1, "x11")
            self.assertIn("only primary display 0", str(cm.exception))
        with patch("openskydive.capture_gates._available_display_count",
                   return_value=3):
            with self.assertRaises(CaptureGateError):
                validate_display_selection(3, "x11")


class TestCliCaptureGates(unittest.TestCase):
    def test_cli_refuses_excluded_app_without_running_capture(self):
        from openskydive import cli
        import argparse
        args = argparse.Namespace(
            display_backend="synthetic", display=0, exclude_app=["Secret"],
            private=None)
        with self.assertRaises(CaptureGateError):
            from openskydive.capture_gates import validate_exclusions
            validate_exclusions(args.display_backend, args.exclude_app)
        # Exclusions never reach frame source resolution in build_session.
        with patch.object(cli, "resolve_frame_source",
                          side_effect=AssertionError("must gate first")):
            with self.assertRaises(CaptureGateError):
                cli.build_session(args)

    def test_cli_refuses_missing_display_before_capture(self):
        import openskydive.cli as cli
        import argparse
        args = argparse.Namespace(
            display_backend="synthetic", display=9, exclude_app=None,
            private=None)
        with patch("openskydive.capture_gates._available_display_count",
                   return_value=1):
            with patch.object(cli, "resolve_frame_source",
                              side_effect=AssertionError("must gate first")):
                with self.assertRaises(CaptureGateError):
                    cli.build_session(args)


if __name__ == "__main__":
    unittest.main()
