import contextlib
import io
import unittest
from types import SimpleNamespace

from openskydive.gui import _error_detail, _log_result, _result_summary


def _ev(kind, text=""):
    return SimpleNamespace(kind=kind, text=text)


def _result(**kw):
    base = dict(executed=[], denied=[], blocked=[], would_execute=[],
                stopped_by=None, events=[])
    base.update(kw)
    return SimpleNamespace(**base)


class TestResultSummary(unittest.TestCase):
    def test_default_and_dry_run_strings_unchanged(self):
        self.assertEqual(_result_summary(_result(executed=["a"])),
                         "Done (1 executed)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], would_execute=["b"])),
            "Done (1 executed · 1 dry-run)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], denied=["d"],
                                    blocked=["b"])),
            "Done (1 executed · 1 denied · 1 blocked)")
        self.assertEqual(
            _result_summary(_result(executed=[], stopped_by="stop")),
            "Stopped (0 executed · stopped: stop)")
        self.assertEqual(_result_summary("error: boom"), "error: boom")

    def test_verified_true_with_and_without_reason(self):
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=True,
                                    verification_reason="frame matches")),
            "Done (1 executed · verified: frame matches)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=True)),
            "Done (1 executed · verified)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=True,
                                    verification_reason="")),
            "Done (1 executed · verified)")

    def test_verified_false_with_and_without_reason(self):
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=False,
                                    verification_reason="state mismatch")),
            "Not verified (1 executed · unverified: state mismatch)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=False)),
            "Not verified (1 executed · unverified)")
        self.assertEqual(
            _result_summary(_result(executed=["a"], verified=False,
                                    verification_reason="")),
            "Not verified (1 executed · unverified)")

    def test_stopped_unverified_with_and_without_reason_no_duplicate(self):
        self.assertEqual(
            _result_summary(_result(executed=[], stopped_by="unverified",
                                    verified=False,
                                    verification_reason="no effect")),
            "Not verified (0 executed · stopped: unverified: no effect)")
        self.assertEqual(
            _result_summary(_result(executed=[], stopped_by="unverified",
                                    verified=False)),
            "Not verified (0 executed · stopped: unverified)")
        self.assertEqual(
            _result_summary(_result(executed=[], stopped_by="unverified",
                                    verification_reason="no proof")),
            "Not verified (0 executed · stopped: unverified: no proof)")

    def test_unset_verifier_with_reason_is_ignored(self):
        # verified is None and not stopped unverified -> legacy exact string.
        self.assertEqual(
            _result_summary(_result(executed=["a"],
                                    verification_reason="ignored")),
            "Done (1 executed)")

    def test_error_detail_includes_verify_error(self):
        res = _result(executed=[], events=[_ev("verify-error", "did not match")])
        self.assertEqual(_error_detail(res), "verify-error: did not match")
        self.assertIn("verify-error: did not match",
                      _result_summary(res))
        self.assertEqual(
            _result_summary(_result(executed=[], events=[
                _ev("verify-error", "")])),
            "Verification failed (0 executed · verify-error)")


class TestLogResult(unittest.TestCase):
    def test_log_result_captures_verify_events(self):
        res = _result(stopped_by="unverified", events=[
            _ev("verify", "checking state"),
            _ev("verify-error", "pixel diff too large"),
            _ev("unverified", "no change observed"),
        ])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _log_result("click it", res)
        out = buf.getvalue()
        self.assertIn("verify:checking state", out)
        self.assertIn("verify-error:pixel diff too large", out)
        self.assertIn("unverified:no change observed", out)
        self.assertIn("stopped_by=unverified", out)


if __name__ == "__main__":
    unittest.main()
