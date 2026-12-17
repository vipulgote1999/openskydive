import base64
import io
import json
import os
import threading
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from openskydive.frames import SyntheticFrameSource
from openskydive.verify import (
    HeuristicVerifier,
    OllayaVerifier,
    OpenAICompatibleVerifier,
    VerificationError,
    VerificationResult,
    parse_verifier_reply,
    resolve_verifier,
)


class TestHeuristicVerifier(unittest.TestCase):
    def test_no_actions_executed(self):
        v = HeuristicVerifier()
        r = v.verify("open the file", history=[], result_events=[])
        self.assertIsInstance(r, VerificationResult)
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "no actions executed")
        self.assertEqual(r.backend, "heuristic")
        self.assertGreaterEqual(r.latency_ms, 0.0)

        # Planner-done alone without an executed action is not enough.
        r = v.verify("x", result_events=[{"kind": "planner-done", "text": "done"}])
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "no actions executed")

        # No events and no history.
        r = v.verify("x")
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "no actions executed")

    def test_failure_events_are_false_with_reason(self):
        v = HeuristicVerifier()
        kinds = [
            "action-failed",
            "blocked",
            "guide-refused",
            "provider-error",
            "deadline",
            "repeat-limit",
            "no-frame",
        ]
        for kind in kinds:
            with self.subTest(kind=kind):
                events = [
                    SimpleNamespace(kind="executed", text="risk=1"),
                    SimpleNamespace(kind=kind, text=f"{kind} detail"),
                ]
                r = v.verify("task", result_events=events)
                self.assertFalse(r.verified)
                self.assertIn(kind, r.reason)
                self.assertIn("detail", r.reason)

    def test_blocked_event_alone_reports_blocked_reason(self):
        v = HeuristicVerifier()
        r = v.verify("task", result_events=[{"kind": "blocked", "text": "unsafe"}])
        self.assertFalse(r.verified)
        self.assertIn("blocked", r.reason)
        self.assertIn("unsafe", r.reason)

    def test_trailing_failure_beats_planner_done(self):
        v = HeuristicVerifier()
        events = [
            {"kind": "executed", "text": "click"},
            {"kind": "planner-done", "text": "done"},
            {"kind": "action-failed", "text": "boom"},
        ]
        r = v.verify("task", result_events=events)
        self.assertFalse(r.verified)
        self.assertIn("boom", r.reason)

    def test_planner_done_not_visually_confirmed(self):
        v = HeuristicVerifier()
        events = [
            SimpleNamespace(kind="executed", text="risk=1"),
            SimpleNamespace(kind="planner-done", text="planner returned no further actions"),
        ]
        r = v.verify("task", result_events=events)
        self.assertFalse(r.verified)
        self.assertIn("planner reported done", r.reason)
        self.assertIn("not visually confirmed", r.reason)
        self.assertAlmostEqual(r.confidence, 0.25)
        self.assertEqual(r.backend, "heuristic")

    def test_actions_without_planner_done_is_false(self):
        v = HeuristicVerifier()
        r = v.verify("task", result_events=[{"kind": "executed"}])
        self.assertFalse(r.verified)
        self.assertIn("planner", r.reason)

    def test_dict_events_and_dry_run_preview_is_not_completion_evidence(self):
        v = HeuristicVerifier()
        # Dict events with a real executed action + planner-done are still
        # not visually confirmed by the heuristic verifier.
        events = [
            {"kind": "executed", "text": "click"},
            {"kind": "planner-done", "text": "done"},
        ]
        r = v.verify("task", result_events=events)
        self.assertFalse(r.verified)
        self.assertIn("not visually confirmed", r.reason)

        # A dry-run preview never counts as completion evidence, even with
        # executed overlay/speak actions and a planner-done claim.
        events = [
            {"kind": "dry-run", "text": "would execute"},
            {"kind": "planner-done", "text": "done"},
        ]
        r = v.verify("task", result_events=events)
        self.assertFalse(r.verified)
        self.assertIn("dry-run", r.reason)

        events = [
            {"kind": "executed", "text": "overlay"},
            {"kind": "dry-run", "text": "would execute"},
            {"kind": "planner-done", "text": "done"},
        ]
        r = v.verify("task", result_events=events)
        self.assertFalse(r.verified)
        self.assertIn("dry-run", r.reason)

        # Planner-done + dry-run alone is still false with a dry-run reason.
        r = v.verify(
            "task",
            result_events=[{"kind": "dry-run"}, {"kind": "planner-done"}],
        )
        self.assertFalse(r.verified)
        self.assertIn("dry-run", r.reason)

    def test_history_fallback(self):
        v = HeuristicVerifier()
        r = v.verify("task", history=["click 10 10", "type hello"])
        self.assertTrue(r.verified)
        self.assertEqual(r.backend, "heuristic")

        r = v.verify("task", history=[])
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "no actions executed")

        r = v.verify("task", history=["click 10 10", "action-failed: backend down"])
        self.assertFalse(r.verified)
        self.assertIn("action-failed", r.reason)

        # Only the last 10 history entries count.
        history = ["error: old failure"] + [f"click {i} {i}" for i in range(10)]
        r = v.verify("task", history=history)
        self.assertTrue(r.verified)

        # Events, when supplied, take precedence over history.
        r = v.verify("task", history=["click 1 1"], result_events=[])
        self.assertFalse(r.verified)


class TestVerifierResolutionDefault(unittest.TestCase):
    def test_openai_verifier_keeps_full_text_resolution_by_default(self):
        # Downscaling a 1080p screenshot to 960px made folder labels
        # unreadable (Nemo 'OpenSkydive Test Folder' falsely rejected).
        from openskydive.verify import OpenAICompatibleVerifier
        v = OpenAICompatibleVerifier(api_key="k", transport=lambda p: {})
        self.assertEqual(v.max_image_width, 1920)


class TestEscalatingVerifier(unittest.TestCase):
    def test_primary_success_does_not_call_fallback(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}
        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="ok",
                                          confidence=0.8, backend="ollaya:m")
        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(verified=True, reason="fb",
                                          confidence=0.9,
                                          backend="openai-compatible:x")
        v = EscalatingVerifier(Primary(), Fallback())
        self.assertEqual(v.name, "ollaya")
        r = v.verify("task", frame=None)
        self.assertTrue(r.verified)
        self.assertEqual(calls["fallback"], 0)
        self.assertEqual(r.backend, "ollaya:m")

    def test_explicit_cell_forces_llm_recheck_even_if_primary_approves(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="looks done",
                                          confidence=0.94, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(verified=False,
                                          reason="579 is in C12, not A1",
                                          confidence=0.95,
                                          backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback())
        r = v.verify("Open LibreOffice Calc and compute 123+456 in cell A1")
        self.assertFalse(r.verified)
        self.assertEqual(calls["fallback"], 1)
        self.assertIn("C12", r.reason)
        r2 = v.verify("Open Calculator and compute 123+456")
        self.assertTrue(r2.verified)
        self.assertEqual(calls["fallback"], 1)

    def test_quoted_literal_forces_llm_recheck_even_if_primary_approves(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="blank slide",
                                          confidence=0.78, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(
                    verified=False,
                    reason="title placeholder is still 'Click to add Title'",
                    confidence=0.98, backend="openai-compatible:x")

        instruction = ("Open LibreOffice Impress, type 'OpenSkydive Title "
                       "Test 48' into the slide title placeholder labeled "
                       "'Click to add Title', and confirm that the title text "
                       "is visible in that placeholder.")
        v = EscalatingVerifier(Primary(), Fallback())
        r = v.verify(instruction)
        self.assertFalse(r.verified)
        self.assertEqual(calls["fallback"], 1)
        self.assertIn("Click to add Title", r.reason)

    def test_named_placeholder_forces_llm_recheck_without_quoted_text(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="looks done",
                                          confidence=0.9, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(verified=False, reason="blank",
                                          confidence=0.95,
                                          backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback())
        r = v.verify("Type hello into the title placeholder")
        self.assertFalse(r.verified)
        self.assertEqual(calls["fallback"], 1)

    def test_explicit_cell_strict_recheck_error_fails_closed(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="ok",
                                          confidence=0.94, backend="ollaya:m")

        class BrokenFallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                raise RuntimeError("llm down")

        v = EscalatingVerifier(Primary(), BrokenFallback())
        with self.assertRaises(RuntimeError):
            v.verify("compute 123+456 in cell A1")

    def test_primary_rejection_escalates_and_accepts_fallback(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=False, reason="low",
                                          confidence=0.2, backend="ollaya:m")
        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="seen",
                                          confidence=0.9,
                                          backend="openai-compatible:x")
        r = EscalatingVerifier(Primary(), Fallback()).verify("task")
        self.assertTrue(r.verified)
        self.assertIn("escalated after ollaya", r.reason)

    def test_primary_rejection_and_fallback_rejection_stays_unverified(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                return VerificationResult(verified=False, reason="low",
                                          confidence=0.2, backend="ollaya:m")
        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                return VerificationResult(verified=False, reason="no",
                                          confidence=0.9,
                                          backend="openai-compatible:x")
        r = EscalatingVerifier(Primary(), Fallback()).verify("task")
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "no")

    def test_primary_error_falls_back(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        class Primary:
            name = "ollaya"
            backend = "ollaya:m"
            def verify(self, *a, **k):
                raise RuntimeError("down")
        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="ok",
                                          confidence=0.9,
                                          backend="openai-compatible:x")
        r = EscalatingVerifier(Primary(), Fallback()).verify("task")
        self.assertTrue(r.verified)

    def test_fast_primary_accept_skips_fallback(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                return VerificationResult(
                    verified=True, reason="fast ok", confidence=0.9,
                    backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(
                    verified=True, reason="fb", confidence=0.9,
                    backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.5)
        r = v.verify("task")
        self.assertTrue(r.verified)
        self.assertEqual(r.backend, "ollaya:m")
        self.assertEqual(r.reason, "fast ok")
        self.assertEqual(calls["fallback"], 0)

    def test_hedged_fallback_runs_concurrently_with_slow_primary(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        primary_started = threading.Event()
        primary_release = threading.Event()
        primary_finished = threading.Event()
        worker = {}
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                worker["thread"] = threading.current_thread()
                primary_started.set()
                try:
                    primary_release.wait(2.0)
                    return VerificationResult(
                        verified=True, reason="slow primary ok",
                        confidence=0.9, backend="ollaya:m")
                finally:
                    primary_finished.set()

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(
                    verified=True, reason="fallback ok",
                    confidence=0.88, backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.02)
        start = time.monotonic()
        r = v.verify("task")
        elapsed = time.monotonic() - start
        self.assertTrue(primary_started.is_set())
        self.assertTrue(r.verified)
        self.assertEqual(r.backend, "openai-compatible:x")
        self.assertEqual(r.reason, "fallback ok "
                         "[hedged: escalated after ollaya still pending]")
        self.assertEqual(calls["fallback"], 1)
        # Overlapped: returned well before the blocked primary finished.
        self.assertLess(elapsed, 0.5)
        self.assertFalse(primary_finished.is_set())
        self.assertTrue(worker["thread"].daemon)

        primary_release.set()
        self.assertTrue(primary_finished.wait(2.0))
        deadline = time.monotonic() + 1.0
        while (time.monotonic() < deadline
               and any(t.name.startswith("verify-") and t.is_alive()
                       for t in threading.enumerate())):
            time.sleep(0.005)
        self.assertFalse(any(t.name.startswith("verify-") and t.is_alive()
                             for t in threading.enumerate()))

    def test_hedged_slow_primary_approval_beats_fallback_rejection(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                time.sleep(0.12)
                return VerificationResult(
                    verified=True, reason="slow primary ok",
                    confidence=0.9, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(
                    verified=False, reason="fallback says no",
                    confidence=0.9, backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.02)
        r = v.verify("task")
        self.assertTrue(r.verified)
        self.assertEqual(r.backend, "ollaya:m")
        self.assertEqual(r.reason, "slow primary ok")
        self.assertEqual(calls["fallback"], 1)

    def test_strict_recheck_skips_primary_and_uses_fallback(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"primary": 0, "fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                calls["primary"] += 1
                return VerificationResult(
                    verified=True, reason="looks done",
                    confidence=0.9, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                calls["fallback"] += 1
                return VerificationResult(
                    verified=False, reason="579 is in C12, not A1",
                    confidence=0.95, backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.02)
        r = v.verify("compute 123+456 in cell A1")
        self.assertFalse(r.verified)
        self.assertEqual(calls, {"primary": 0, "fallback": 1})
        self.assertEqual(r.backend, "openai-compatible:x")
        self.assertEqual(r.reason, "579 is in C12, not A1")

    def test_strict_recheck_fallback_approval_annotated_without_primary(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"primary": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                calls["primary"] += 1
                return VerificationResult(
                    verified=True, reason="looks done",
                    confidence=0.9, backend="ollaya:m")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                return VerificationResult(
                    verified=True, reason="literal visible",
                    confidence=0.9, backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.02)
        r = v.verify("type 'Hello' into the title placeholder")
        self.assertTrue(r.verified)
        self.assertEqual(calls["primary"], 0)
        self.assertEqual(r.backend, "openai-compatible:x")
        self.assertIn("rechecked for explicit target/literal", r.reason)
        self.assertIn("local primary skipped", r.reason)

    def test_strict_fallback_error_still_fails_closed_without_primary(self):
        from openskydive.verify import EscalatingVerifier
        calls = {"primary": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                calls["primary"] += 1
                raise AssertionError("primary must be skipped for strict")

        class BrokenFallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                raise RuntimeError("llm down")

        v = EscalatingVerifier(Primary(), BrokenFallback(), hedge_s=0.01)
        with self.assertRaises(RuntimeError):
            v.verify("compute 123+456 in cell A1")
        self.assertEqual(calls["primary"], 0)

    def test_primary_timeout_error_with_fallback_true_accepts(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                raise VerificationError("ollaya verifier timed out")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                return VerificationResult(
                    verified=True, reason="fallback confirms",
                    confidence=0.9, backend="openai-compatible:x")

        r = EscalatingVerifier(Primary(), Fallback()).verify("task")
        self.assertTrue(r.verified)
        self.assertEqual(r.backend, "openai-compatible:x")
        self.assertEqual(r.reason, "fallback confirms")

    def test_primary_error_with_fallback_false_fails_closed(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                raise VerificationError("ollaya verifier timed out")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                return VerificationResult(
                    verified=False, reason="target not visible",
                    confidence=0.9, backend="openai-compatible:x")

        r = EscalatingVerifier(Primary(), Fallback()).verify("task")
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "target not visible")

    def test_hedged_primary_timeout_with_fallback_false_fails_closed(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                time.sleep(0.08)
                raise VerificationError("ollaya verifier timed out")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                return VerificationResult(
                    verified=False, reason="target not visible",
                    confidence=0.9, backend="openai-compatible:x")

        v = EscalatingVerifier(Primary(), Fallback(), hedge_s=0.01)
        r = v.verify("task")
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "target not visible")
        self.assertTrue(v.primary_unhealthy)

    def test_hedged_strict_fallback_error_with_approved_primary_raises(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                time.sleep(0.06)
                return VerificationResult(
                    verified=True, reason="looks done",
                    confidence=0.9, backend="ollaya:m")

        class BrokenFallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                raise RuntimeError("llm down")

        v = EscalatingVerifier(Primary(), BrokenFallback(), hedge_s=0.01)
        with self.assertRaises(RuntimeError):
            v.verify("compute 123+456 in cell A1")

    def test_primary_error_circuit_breaker_skips_primary_on_next_call(self):
        from openskydive.verify import EscalatingVerifier, VerificationResult
        calls = {"primary": 0, "fallback": 0}

        class Primary:
            name = "ollaya"
            backend = "ollaya:m"

            def verify(self, *a, **k):
                calls["primary"] += 1
                raise RuntimeError("primary down")

        class Fallback:
            name = "openai-compatible"
            backend = "openai-compatible:x"

            def verify(self, *a, **k):
                calls["fallback"] += 1
                if calls["fallback"] == 1:
                    return VerificationResult(
                        verified=True, reason="ok", confidence=0.9,
                        backend="openai-compatible:x")
                raise RuntimeError("fallback failed too")

        v = EscalatingVerifier(Primary(), Fallback())
        self.assertFalse(v.primary_unhealthy)
        r1 = v.verify("task")
        self.assertTrue(r1.verified)
        self.assertEqual(calls, {"primary": 1, "fallback": 1})
        self.assertTrue(v.primary_unhealthy)

        # Subsequent calls bypass the unhealthy primary entirely and remain
        # fail-closed if the fallback itself fails.
        with self.assertRaises(RuntimeError):
            v.verify("task")
        self.assertEqual(calls, {"primary": 1, "fallback": 2})


class TestOllayaVerifier(unittest.TestCase):
    def test_timeout_default_and_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            v = OllayaVerifier(transport=lambda p: self._answers(0.8))
            self.assertEqual(v.timeout, 8.0)

        with mock.patch.dict(
            os.environ, {"OPENSKYDIVE_OLLAYA_TIMEOUT": "3.5"}, clear=True
        ):
            v = OllayaVerifier(transport=lambda p: self._answers(0.8))
            self.assertEqual(v.timeout, 3.5)

        with mock.patch.dict(
            os.environ,
            {
                "OPENSKYDIVE_OLLAYA_VERIFIER_TIMEOUT": "2.25",
                "OPENSKYDIVE_OLLAYA_TIMEOUT": "3.5",
            },
            clear=True,
        ):
            v = OllayaVerifier(transport=lambda p: self._answers(0.8))
            self.assertEqual(v.timeout, 2.25)

        with mock.patch.dict(
            os.environ, {"OPENSKYDIVE_OLLAYA_TIMEOUT": "3.5"}, clear=True
        ):
            v = OllayaVerifier(
                timeout=1.5, transport=lambda p: self._answers(0.8))
            self.assertEqual(v.timeout, 1.5)

    def _answers(self, noul, choice="completed", conf=0.6):
        return {"answers": {
            "completed": {"type": "noul", "noul": noul},
            "status": {"type": "choice", "choice": choice,
                       "confidence": conf,
                       "probabilities": {choice: conf}},
        }}

    def test_resolve_default_model(self):
        v = resolve_verifier("ollaya")
        self.assertIsInstance(v, OllayaVerifier)
        self.assertEqual(v.model, "d1:3b-vision")
        v2 = resolve_verifier("ollaya:d1:3b-vision")
        self.assertEqual(v2.model, "d1:3b-vision")
        with self.assertRaises(ValueError):
            resolve_verifier("ollaya:")

    def test_approved_completion_needs_probability_and_status(self):
        seen = []

        def transport(payload):
            seen.append(payload)
            return self._answers(0.82, "completed", 0.63)

        frame = SyntheticFrameSource(640, 400).grab(1)
        v = OllayaVerifier("d1:3b-vision", transport=transport)
        r = v.verify("play lofi video", frame=frame,
                     history=["open_url url='https://youtube.com'"],
                     result_events=[{"kind": "executed", "text": "click"}])
        self.assertTrue(r.verified)
        self.assertIn("completed=0.82", r.reason)
        self.assertEqual(r.backend, "ollaya:d1:3b-vision")
        payload = seen[0]
        self.assertEqual(payload["model"], "d1:3b-vision")
        self.assertEqual(len(payload["images"]), 1)
        self.assertTrue(payload["images"][0].startswith("data:image/png;base64,"))
        self.assertEqual(payload["questions"]["completed"]["type"], "noul")
        self.assertEqual(payload["questions"]["status"]["type"], "choice")
        self.assertIn("play lofi video", payload["state"])

    def test_low_probability_is_not_verified_even_with_low_confidence(self):
        frame = SyntheticFrameSource(640, 400).grab(1)
        for noul, choice in ((0.55, "completed"), (0.30, "in_progress"),
                             (0.49, "paused")):
            with self.subTest(noul=noul, choice=choice):
                v = OllayaVerifier(
                    transport=lambda p, n=noul, c=choice: self._answers(n, c))
                r = v.verify("task", frame=frame)
                self.assertFalse(r.verified)
                self.assertIn("not confirmed", r.reason)

    def test_high_noul_with_low_completed_state_prob_rejected(self):
        frame = SyntheticFrameSource(640, 400).grab(1)
        def answers(payload):
            return {"answers": {
                "completed": {"type": "noul", "noul": 0.67},
                "status": {"type": "choice", "choice": "completed",
                           "confidence": 0.14,
                           "probabilities": {"completed": 0.354,
                                             "in_progress": 0.259,
                                             "paused": 0.298,
                                             "failed": 0.089}},
            }}
        v = OllayaVerifier(transport=answers)
        r = v.verify("open calculator and compute", frame=frame)
        self.assertFalse(r.verified)
        self.assertIn("completed-state probability", r.reason)

    def test_noul_threshold_with_healthy_completed_prob_accepts(self):
        frame = SyntheticFrameSource(640, 400).grab(1)
        def answers(payload):
            return {"answers": {
                "completed": {"type": "noul", "noul": 0.68},
                "status": {"type": "choice", "choice": "completed",
                           "confidence": 0.40,
                           "probabilities": {"completed": 0.548,
                                             "in_progress": 0.078,
                                             "paused": 0.187,
                                             "failed": 0.187}},
            }}
        v = OllayaVerifier(transport=answers)
        self.assertTrue(v.verify("task", frame=frame).verified)

    def test_image_downscaled_to_max_width(self):
        import io
        from PIL import Image
        seen = []

        def transport(payload):
            seen.append(payload)
            return self._answers(0.8, "completed")

        w, h = 1920, 1080
        frame = type("F", (), {"width": w, "height": h, "pixels": b"\x80" * (w * h * 3),
                               "encoded": None})()
        v = OllayaVerifier(transport=transport, max_image_width=960)
        v.verify("task", frame=frame)
        url = seen[0]["images"][0]
        raw = base64.b64decode(url.split(",", 1)[1])
        im = Image.open(io.BytesIO(raw))
        self.assertLessEqual(im.width, 960)

    def test_missing_frame_or_bad_response_raises_verification_error(self):
        v = OllayaVerifier(transport=lambda p: self._answers(0.8))
        with self.assertRaises(VerificationError):
            v.verify("task", frame=None)
        bad = OllayaVerifier(transport=lambda p: {"answers": {}})
        frame = SyntheticFrameSource(320, 200).grab(1)
        with self.assertRaises(VerificationError):
            bad.verify("task", frame=frame)


class TestVerifierPromptCreationGuard(unittest.TestCase):
    def test_prompt_rejects_preexisting_content_without_creation_actions(self):
        from openskydive import verify
        self.assertIn("already exists on screen", verify._SYSTEM_PROMPT)
        self.assertIn("action history shows the agent created", verify._SYSTEM_PROMPT)
        self.assertIn("saved filename/path", verify._SYSTEM_PROMPT)
        self.assertIn("file-manager window", verify._SYSTEM_PROMPT)


class TestVerifierNoisyInstructionGuidance(unittest.TestCase):
    def test_prompt_interprets_noisy_typos_and_ignores_unrequested_fields(self):
        from openskydive import verify
        low = verify._SYSTEM_PROMPT.lower()
        self.assertIn("speech-to-text", low)
        self.assertIn("gmail dot com", low)
        self.assertIn("rategmail.com", low)
        self.assertIn("only requirements actually stated", low)
        self.assertIn("email subject", low)
        self.assertIn("do not require optional fields", low)
        self.assertIn("missing or wrong requested", low)

    def test_ollaya_question_interprets_noisy_instruction(self):
        from openskydive.verify import OllayaVerifier, VerificationResult
        frame = SyntheticFrameSource(320, 200).grab(1)
        captured = {}

        def transport(payload):
            captured["q"] = payload["questions"]["completed"]["instructions"]
            return {"answers": {
                "completed": {"noul": 0.8},
                "status": {"choice": "completed", "confidence": 0.8,
                           "probabilities": {"completed": 0.8}},
            }}

        r = OllayaVerifier(transport=transport).verify("task with typo", frame=frame)
        self.assertTrue(r.verified)
        q = captured["q"].lower()
        self.assertIn("intended requested result", q)
        self.assertIn("speech-to-text", q)
        self.assertIn("unrequested optional fields", q)


class TestCreationProvenanceGuard(unittest.TestCase):
    def test_draw_task_with_only_navigation_is_rejected(self):
        from openskydive.verify import creation_provenance_error
        hist = ["open_app app='Google Chrome'", "wait seconds=2",
                "key keys=['ctrl', 'L']",
                "type text='https://excalidraw.com'",
                "key keys=['Return']", "wait seconds=4"]
        err = creation_provenance_error(
            "Open Chrome and go to Excalidraw and draw a transformer architecture",
            hist)
        self.assertIsNotNone(err)
        self.assertIn("no creation/modification", err)

    def test_draw_task_with_pointer_or_content_type_passes(self):
        from openskydive.verify import creation_provenance_error
        task = "Open Excalidraw and draw a transformer architecture"
        base = ["open_url url='https://excalidraw.com'", "wait seconds=3"]
        self.assertIsNone(creation_provenance_error(
            task, base + ["drag x1=10 y1=10 x=200 y=100"]))
        self.assertIsNone(creation_provenance_error(
            task, base + ["type text='Input Embedding'"]))
        # Paths/URLs typed in a location bar are navigation, not creation.
        self.assertIsNotNone(creation_provenance_error(
            task, base + ["type text='/home/user/file.txt'"]))
        self.assertIsNotNone(creation_provenance_error(
            task, base + ["type text='https://example.com'"]))
        # Plain open/search tasks do not need creation evidence.
        self.assertIsNone(creation_provenance_error(
            "Open Wikipedia in Chrome", base + ["wait seconds=1"]))
        # Gmail compose has typed content after navigation.
        gmail = ["open_url url='https://mail.google.com/mail/u/0/#inbox?compose=new'",
                 "wait seconds=5", "type text='vipulgote5@gmail.com'",
                 "key keys=['Return']", "type text='Hello'"]
        self.assertIsNone(creation_provenance_error(
            "Draft an email in Gmail to vipulgote5@gmail.com", gmail))


class TestOpenAICompatibleVerifier(unittest.TestCase):
    def api_response(self, content):
        return {"choices": [{"message": {"content": content}}]}

    def frame(self):
        return SyntheticFrameSource(320, 200).grab(1)

    def test_request_payload_and_true_verdict(self):
        captured = {}
        content = json.dumps(
            {"verified": True, "reason": "The file is visible.", "confidence": 0.9}
        )

        def transport(payload):
            captured["payload"] = payload
            return self.api_response(content)

        verifier = OpenAICompatibleVerifier(
            "test-key",
            base_url="http://example.invalid/v1",
            model="m1",
            transport=transport,
        )
        history = [f"step-{i:03d}" for i in range(25)]
        events = [{"kind": "planner-done", "text": "done"}]
        r = verifier.verify(
            "open the report",
            frame=self.frame(),
            history=history,
            result_events=events,
            attempts=2,
        )
        self.assertTrue(r.verified)
        self.assertEqual(r.reason, "The file is visible.")
        self.assertAlmostEqual(r.confidence, 0.9)
        self.assertEqual(r.backend, "openai-compatible:m1")
        self.assertGreaterEqual(r.latency_ms, 0.0)

        payload = captured["payload"]
        self.assertEqual(payload["model"], "m1")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["temperature"], 0)
        system = payload["messages"][0]
        self.assertEqual(system["role"], "system")
        self.assertIn("verified", system["content"])
        self.assertIn("false", system["content"].lower())
        self.assertIn("screenshot", system["content"].lower())

        user = payload["messages"][1]
        self.assertEqual(user["role"], "user")
        self.assertIsInstance(user["content"], list)
        text = user["content"][0]["text"]
        self.assertEqual(user["content"][0]["type"], "text")
        self.assertIn("open the report", text)
        self.assertIn("Actions executed so far", text)
        self.assertIn("Planner reported done", text)
        # Last 20 only.
        self.assertIn("step-024", text)
        self.assertIn("step-005", text)
        self.assertNotIn("step-004", text)
        self.assertNotIn("step-000", text)

        image_part = user["content"][1]
        self.assertEqual(image_part["type"], "image_url")
        url = image_part["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        raw = base64.b64decode(url.split(",", 1)[1])
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_no_image_when_frame_none(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return self.api_response(
                json.dumps({"verified": False, "reason": "Nothing shown.", "confidence": 0.2})
            )

        verifier = OpenAICompatibleVerifier("test-key", transport=transport)
        r = verifier.verify("do something", frame=None, history=["click 1 1"])
        self.assertFalse(r.verified)
        self.assertEqual(r.reason, "Nothing shown.")
        self.assertAlmostEqual(r.confidence, 0.2)

        payload = captured["payload"]
        user = payload["messages"][1]
        self.assertIsInstance(user["content"], str)
        self.assertIn("do something", user["content"])
        self.assertIn("click 1 1", user["content"])
        self.assertNotIn("image_url", json.dumps(payload))
        self.assertNotIn("data:image", json.dumps(payload))
        self.assertNotIn("Planner reported done", user["content"])

    def test_clamps_confidence_and_handles_missing_confidence(self):
        def make(conf):
            obj = {"verified": True, "reason": "ok"}
            if conf is not ...:
                obj["confidence"] = conf
            return self.api_response(json.dumps(obj))

        verifier = OpenAICompatibleVerifier("k", transport=lambda p: make(1.7))
        self.assertEqual(verifier.verify("x").confidence, 1.0)

        verifier = OpenAICompatibleVerifier("k", transport=lambda p: make(-0.3))
        self.assertEqual(verifier.verify("x").confidence, 0.0)

        verifier = OpenAICompatibleVerifier("k", transport=lambda p: make(...))
        self.assertIsNone(verifier.verify("x").confidence)

    def test_fenced_json_reply(self):
        content = '```json\n{"verified": true, "reason": "ok", "confidence": 0.75}\n```'
        verifier = OpenAICompatibleVerifier(
            "k", transport=lambda p: self.api_response(content)
        )
        r = verifier.verify("x")
        self.assertTrue(r.verified)
        self.assertAlmostEqual(r.confidence, 0.75)

        # Single-line fenced JSON (optional language tag).
        for inline in (
            '```json {"verified": true, "reason": "inline", "confidence": 0.5}```',
            '```{"verified": true, "reason": "inline", "confidence": 0.5}```',
        ):
            with self.subTest(inline=inline):
                verifier = OpenAICompatibleVerifier(
                    "k", transport=lambda p, c=inline: self.api_response(c)
                )
                r = verifier.verify("x")
                self.assertTrue(r.verified)
                self.assertEqual(r.reason, "inline")
                self.assertAlmostEqual(r.confidence, 0.5)

    def test_payload_includes_preview_and_failure_context(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return self.api_response(
                json.dumps({"verified": False, "reason": "preview only"})
            )

        verifier = OpenAICompatibleVerifier("k", transport=transport)
        verifier.verify(
            "click the button",
            frame=None,
            history=["click x=5 y=6", "type hi"],
            result_events=[
                {"kind": "dry-run", "text": "would execute",
                 "action": "click x=5 y=6"},
                {"kind": "blocked", "text": "unsafe"},
                {"kind": "planner-done", "text": "done"},
            ],
        )
        text = captured["payload"]["messages"][1]["content"]
        self.assertIn("Actions executed so far", text)
        executed_section, _, rest = text.partition(
            "Dry-run previewed actions (NOT executed; no desktop input sent):"
        )
        self.assertIn("type hi", executed_section)
        self.assertNotIn("click x=5 y=6", executed_section)
        self.assertIn("click x=5 y=6", rest)
        self.assertIn("Preview/failure events", rest)
        self.assertIn("dry-run: would execute", rest)
        self.assertIn("blocked: unsafe", rest)
        self.assertIn("dry-run", rest.lower())
        self.assertIn("Planner reported done", text)

        # Failure-only events are also surfaced to the LLM verifier.
        verifier.verify(
            "click the button",
            frame=None,
            history=["click x=5 y=6"],
            result_events=[
                {"kind": "action-failed", "text": "backend down"},
                {"kind": "verify-error", "text": "bad reply"},
            ],
        )
        text2 = captured["payload"]["messages"][1]["content"]
        self.assertIn("action-failed: backend down", text2)
        self.assertIn("verify-error: bad reply", text2)

    def test_transport_may_return_json_string_or_direct_verdict(self):
        verifier = OpenAICompatibleVerifier(
            "k",
            transport=lambda p: json.dumps(
                {"choices": [{"message": {"content": '{"verified": false, "reason": "no"}'}}]}
            ),
        )
        self.assertFalse(verifier.verify("x").verified)

        verifier = OpenAICompatibleVerifier(
            "k",
            transport=lambda p: {"verified": True, "reason": "direct", "confidence": 0.8},
        )
        r = verifier.verify("x")
        self.assertTrue(r.verified)
        self.assertEqual(r.reason, "direct")

    def test_malformed_replies_raise(self):
        bad_transports = [
            lambda p: self.api_response("not json"),
            lambda p: "not json at all",
            lambda p: {"choices": []},
            lambda p: {"choices": [{"message": {"content": '{"reason": "no verified"}'}}]},
            lambda p: self.api_response(json.dumps({"verified": "yes"})),
            lambda p: self.api_response(json.dumps({"verified": 1})),
            lambda p: self.api_response(
                json.dumps({"verified": True, "reason": "x", "confidence": "high"})
            ),
            lambda p: self.api_response(
                json.dumps({"verified": True, "reason": "x", "confidence": True})
            ),
            lambda p: {"nope": 1},
        ]
        for transport in bad_transports:
            with self.subTest(transport=transport):
                verifier = OpenAICompatibleVerifier("k", transport=transport)
                with self.assertRaises(VerificationError):
                    verifier.verify("x")

    def test_http_error_and_transport_error_raise_verification_error(self):
        def raise_http(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 500, "Server Error", hdrs={}, fp=io.BytesIO(b"oops")
            )

        verifier = OpenAICompatibleVerifier("k")
        with mock.patch("openskydive.verify.urllib.request.urlopen", side_effect=raise_http):
            with self.assertRaises(VerificationError):
                verifier.verify("x")

        def boom(payload):
            raise OSError("network down")

        verifier = OpenAICompatibleVerifier("k", transport=boom)
        with self.assertRaises(VerificationError):
            verifier.verify("x")

    def test_http_request_includes_browser_ua_and_opencode_session_header(self):
        captured = {}

        response_body = json.dumps(self.api_response(
            json.dumps({"verified": True, "reason": "ok",
                        "confidence": 0.9}))).encode()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return response_body

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            return FakeResponse()

        verifier = OpenAICompatibleVerifier(
            "test-key-1234567890", base_url="https://opencode.ai/zen/go/v1",
            model="m1")
        with mock.patch("openskydive.verify.urllib.request.urlopen",
                        side_effect=fake_urlopen):
            r = verifier.verify("x")
        self.assertTrue(r.verified)
        req = captured["req"]
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertIn("Mozilla/5.0", headers.get("user-agent", ""))
        self.assertTrue(headers.get("x-opencode-session"))
        self.assertTrue(headers.get("authorization", "").startswith("Bearer "))
        self.assertEqual(req.full_url,
                         "https://opencode.ai/zen/go/v1/chat/completions")

    def test_http_403_reports_status_and_redacted_body(self):
        body_secret = "sk-http-body-secret-1234567890"

        def raise_403(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", hdrs={},
                fp=io.BytesIO(('{"error":"blocked by gateway","token":"'
                               + body_secret + '"}').encode()))

        verifier = OpenAICompatibleVerifier("test-key-1234567890")
        with mock.patch("openskydive.verify.urllib.request.urlopen",
                        side_effect=raise_403):
            with self.assertRaises(VerificationError) as ctx:
                verifier.verify("x")
        message = str(ctx.exception)
        self.assertIn("HTTP 403", message)
        self.assertIn("blocked by gateway", message)
        self.assertNotIn(body_secret, message)
        self.assertNotIn("test-key-1234567890", message)
        self.assertIn("[redacted]", message)

    def test_large_frame_payload_uses_bounded_jpeg(self):
        try:
            import PIL  # noqa: F401
        except Exception:
            self.skipTest("Pillow not installed")
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return self.api_response(
                json.dumps({"verified": False, "reason": "no", "confidence": 0.1}))

        verifier = OpenAICompatibleVerifier(
            "test-key-1234567890", transport=transport,
            max_image_width=960)
        w, h = 1920, 1080
        pixels = os.urandom(w * h * 3)
        frame = type("F", (), {"seq": 1, "timestamp": 0.0, "width": w,
                               "height": h, "source": "synthetic",
                               "pixels": bytes(pixels), "encoded": None})()
        verifier.verify("x", frame=frame)
        payload = captured["payload"]
        user = payload["messages"][1]
        image_url = user["content"][1]["image_url"]["url"]
        self.assertTrue(image_url.startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(image_url.split(",", 1)[1])
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertLessEqual(len(image_url.split(",", 1)[1]), 220_000)
        self.assertLess(len(json.dumps(payload)), 500_000)

    def test_missing_api_key_without_transport(self):
        verifier = OpenAICompatibleVerifier("")
        with self.assertRaises(VerificationError) as ctx:
            verifier.verify("x")
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertIn("OPENAI_API_KEY is not set", str(ctx.exception))

        # A transport needs no key.
        verifier = OpenAICompatibleVerifier(
            "",
            transport=lambda p: {"verified": False, "reason": "none"},
        )
        self.assertFalse(verifier.verify("x").verified)

    def test_credentials_and_reply_errors_are_redacted(self):
        secret = "sk-secret-1234567890abcdef"
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=False):
            def leaky(payload):
                raise RuntimeError(f"Authorization failed for key {secret}")

            verifier = OpenAICompatibleVerifier(secret, transport=leaky)
            with self.assertRaises(VerificationError) as ctx:
                verifier.verify("x")
            message = str(ctx.exception)
            self.assertNotIn(secret, message)
            self.assertIn("[redacted]", message)

            # Reply errors must not echo a secret either.
            verifier = OpenAICompatibleVerifier(
                secret,
                transport=lambda p: self.api_response(
                    f"not json, token was {secret}"
                ),
            )
            with self.assertRaises(VerificationError) as ctx:
                verifier.verify("x")
            self.assertNotIn(secret, str(ctx.exception))

            # Arbitrary key not matching sk- shape is redacted via extra too.
            custom = "custom-very-secret-value"
            verifier = OpenAICompatibleVerifier(
                custom, transport=lambda p: (_ for _ in ()).throw(RuntimeError(custom))
            )
            with self.assertRaises(VerificationError) as ctx:
                verifier.verify("x")
            self.assertNotIn(custom, str(ctx.exception))

    def test_parse_stage_errors_are_redacted(self):
        secret = "custom-parse-secret-value"
        verifier = OpenAICompatibleVerifier(
            secret,
            transport=lambda p: self.api_response('{"verified": true}'),
        )
        with mock.patch(
            "openskydive.verify.parse_verifier_reply",
            side_effect=VerificationError(f"bad parse included {secret}"),
        ):
            with self.assertRaises(VerificationError) as ctx:
                verifier.verify("x")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))

    def test_parse_verifier_reply_helper(self):
        r = parse_verifier_reply(
            self.api_response('{"verified": true, "reason": "ok", "confidence": 0.5}')
        )
        self.assertTrue(r.verified)
        self.assertEqual(r.reason, "ok")
        self.assertAlmostEqual(r.confidence, 0.5)
        with self.assertRaises(VerificationError):
            parse_verifier_reply("{}")

    def test_confidence_overflow_and_non_finite_raise_verification_error(self):
        for confidence in (10 ** 400, -(10 ** 400), float("inf"), float("nan")):
            with self.subTest(confidence=type(confidence).__name__):
                with self.assertRaises(VerificationError):
                    parse_verifier_reply(
                        {"verified": True, "reason": "ok", "confidence": confidence}
                    )
        with self.assertRaises(VerificationError):
            parse_verifier_reply(
                self.api_response(
                    json.dumps({"verified": True, "confidence": 10 ** 400})
                )
            )


class TestResolveVerifier(unittest.TestCase):
    def test_none_off_heuristic_local_unknown(self):
        self.assertIsNone(resolve_verifier(None))
        self.assertIsNone(resolve_verifier("off"))
        self.assertIsNone(resolve_verifier("  OFF  "))
        self.assertIsInstance(resolve_verifier("heuristic"), HeuristicVerifier)
        self.assertIsInstance(resolve_verifier("local"), HeuristicVerifier)
        with self.assertRaises(ValueError):
            resolve_verifier("bogus")
        with self.assertRaises(ValueError):
            resolve_verifier("")
        with self.assertRaises(ValueError):
            resolve_verifier("   ")

    def test_openai_compatible_env_and_model_override(self):
        env = {
            "OPENAI_API_KEY": "sk-test",
            "OPENAI_BASE_URL": "https://llm.example/v1",
            "OPENAI_MODEL": "env-model",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            v = resolve_verifier("openai-compatible")
            self.assertIsInstance(v, OpenAICompatibleVerifier)
            self.assertEqual(v.api_key, "sk-test")
            self.assertEqual(v.base_url, "https://llm.example/v1")
            self.assertEqual(v.model, "env-model")

            v = resolve_verifier("openai-compatible:override-model")
            self.assertEqual(v.model, "override-model")
            self.assertEqual(v.api_key, "sk-test")

    def test_openai_compatible_defaults_and_explicit_overrides(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            v = resolve_verifier("openai-compatible")
            self.assertEqual(v.base_url, "https://api.openai.com/v1")
            self.assertEqual(v.model, "gpt-4o-mini")

        with mock.patch.dict(os.environ, {}, clear=True):
            v = resolve_verifier(
                "openai-compatible",
                api_key="explicit",
                base_url="http://local/v1",
                model="explicit-model",
            )
            self.assertEqual(v.api_key, "explicit")
            self.assertEqual(v.base_url, "http://local/v1")
            self.assertEqual(v.model, "explicit-model")

            # A transport allows resolving without a key.
            v = resolve_verifier(
                "openai-compatible:model-x",
                transport=lambda p: {"verified": True, "reason": "ok"},
            )
            self.assertEqual(v.model, "model-x")
            self.assertEqual(v.api_key, "")

    def test_openai_compatible_missing_key_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                resolve_verifier("openai-compatible")

    def test_openai_compatible_empty_model_suffix_and_empty_model_raise(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=True):
            for spec in (
                "openai-compatible:",
                "openai-compatible:   ",
                "OpenAI-Compatible:",
            ):
                with self.subTest(spec=spec):
                    with self.assertRaisesRegex(
                        ValueError, "verifier model after ':' must not be empty"
                    ):
                        resolve_verifier(spec)
            for bad_model in ("", "   "):
                with self.subTest(model=bad_model):
                    with self.assertRaisesRegex(
                        ValueError, "verifier model must not be empty"
                    ):
                        resolve_verifier("openai-compatible", model=bad_model)
        # Even a transport does not make an empty explicit model valid.
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "verifier model must not be empty"):
                resolve_verifier(
                    "openai-compatible",
                    model="",
                    transport=lambda p: {"verified": False},
                )


class TestVerifierFailureAndResultCriteria(unittest.TestCase):
    def test_heuristic_rejects_failed_marker_in_history(self):
        v = HeuristicVerifier()
        r = v.verify(
            "play a video",
            history=["open_url url='https://www.youtube.com'",
                     "FAILED: open_app app='Chrome' — gtk-launch failed"],
        )
        self.assertFalse(r.verified)
        self.assertIn("failure in action history", r.reason)
        self.assertIn("FAILED", r.reason)

    def test_payload_separates_failed_history_and_requires_actual_result(self):
        captured = {}
        def transport(payload):
            captured["payload"] = payload
            return {"choices": [{"message": {"content": json.dumps(
                {"verified": False, "reason": "video not playing",
                 "confidence": 0.2})}}]}

        verifier = OpenAICompatibleVerifier("k", transport=transport)
        r = verifier.verify(
            "Open Chrome, navigate to YouTube and play a video",
            frame=None,
            history=[
                "open_url url='https://www.youtube.com'",
                "FAILED: open_app app='Chrome' — gtk-launch failed",
            ],
            result_events=[
                {"kind": "action-failed",
                 "text": "gtk-launch failed",
                 "action": "open_app app='Chrome'"},
                {"kind": "planner-done", "text": "done"},
            ],
        )
        self.assertFalse(r.verified)
        payload = captured["payload"]
        system = payload["messages"][0]["content"]
        self.assertIn("Merely opening", system)
        self.assertIn("video is actually playing", system)
        self.assertIn("dry-run previews are not evidence", system)
        text = payload["messages"][1]["content"]
        executed_part, sep, failed_part = text.partition(
            "Failed action attempts in history (NOT evidence of completed actions):")
        self.assertTrue(sep)
        self.assertIn("open_url url='https://www.youtube.com'", executed_part)
        self.assertNotIn("FAILED: open_app", executed_part)
        self.assertIn("FAILED: open_app app='Chrome'", failed_part)
        self.assertIn("action-failed: gtk-launch failed", failed_part)
        self.assertIn("Planner reported done", failed_part)


if __name__ == "__main__":
    unittest.main()
