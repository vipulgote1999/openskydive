import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from openskydive.actions import Action
from openskydive.frames import FrameProducer, SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.verify import (
    HeuristicVerifier,
    OpenAICompatibleVerifier,
    VerificationError,
    VerificationResult,
)


class ScriptedVerifier:
    name = "scripted"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def verify(self, instruction, frame=None, history=None,
               result_events=None, attempts=1):
        events = list(result_events or [])
        self.calls.append({
            "instruction": instruction,
            "frame": frame,
            "history": list(history or []),
            "event_kinds": [getattr(e, "kind", "") for e in events],
            "attempts": attempts,
        })
        if not self.outcomes:
            raise AssertionError("verifier called more times than scripted")
        item = self.outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(self, instruction, attempts)
        return item


class ScriptedProvider:
    name = "scripted"

    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = 0
        self.instructions = []
        self.histories = []

    def plan(self, instruction, frame, history):
        self.calls += 1
        self.instructions.append(instruction)
        self.histories.append(list(history))
        idx = self.calls - 1
        if idx < len(self.batches):
            batch = self.batches[idx]
            if callable(batch):
                return batch(instruction, frame, history)
            return list(batch)
        return []


class AudioProvider:
    name = "audio"

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0
        self.histories = []

    def plan_from_audio(self, chunks, frame, history):
        self.calls += 1
        self.histories.append(list(history))
        return list(self.actions)


class CountingGuard(SafetyGuard):
    def __init__(self, confirmer=None):
        self.confirm_calls = 0

        def counting_confirmer(action):
            self.confirm_calls += 1
            if confirmer is not None:
                return confirmer(action)
            return True

        super().__init__(confirmer=counting_confirmer)
        self.authorize_calls = 0

    def authorize(self, action):
        self.authorize_calls += 1
        return super().authorize(action)


class DenyAllGuard(SafetyGuard):
    def authorize(self, action):
        raise PermissionError("denied by test policy")


def make_session(provider=None, guard=None, verifier=None, **cfg):
    backend = SyntheticInputBackend()
    cfg.setdefault("fps", 50)
    cfg.setdefault("frame_wait_timeout", 0.05)
    cfg.setdefault("post_action_settle_s", 0.0)
    cfg.setdefault("instant_commands", False)
    cfg.setdefault("verifier", verifier)
    if provider is None:
        provider = MockProvider()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        guard=guard or SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(**cfg))
    return session, backend


def kinds(result):
    return [e.kind for e in result.events]


class TestSessionVerification(unittest.TestCase):
    def test_verified_accept_emits_planner_done_and_stores_fields(self):
        verdict = VerificationResult(
            verified=True, reason="target visible", confidence=0.9,
            backend="scripted")
        verifier = ScriptedVerifier([verdict])
        provider = ScriptedProvider([[]])
        s, backend = make_session(provider=provider, verifier=verifier)
        r = s.run_instruction("open the report")

        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(verifier.calls), 1)
        call = verifier.calls[0]
        self.assertEqual(call["instruction"], "open the report")
        self.assertEqual(call["attempts"], 1)
        self.assertEqual(call["event_kinds"][-1], "planner-done")
        self.assertNotIn("planner-done", call["event_kinds"][:-1])
        self.assertIsNotNone(call["frame"])

        self.assertIs(r.verification, verdict)
        self.assertTrue(r.verified)
        self.assertEqual(r.verification_reason, "target visible")
        self.assertIsNone(r.stopped_by)
        self.assertEqual(kinds(r).count("verify"), 1)
        self.assertEqual(kinds(r).count("planner-done"), 1)
        verify_ev = next(e for e in r.events if e.kind == "verify")
        self.assertIn("attempt 1: verified", verify_ev.text)
        self.assertIn("backend scripted", verify_ev.text)
        self.assertIn("confidence 0.90", verify_ev.text)
        self.assertIn("target visible", verify_ev.text)
        self.assertEqual(backend.executed, [])

    def test_reject_feedback_round_trip_then_accept(self):
        first = VerificationResult(
            verified=False, reason="screen unchanged", confidence=0.2,
            backend="scripted")
        second = VerificationResult(
            verified=True, reason="done visible", confidence=0.95,
            backend="scripted")
        verifier = ScriptedVerifier([first, second])
        provider = ScriptedProvider([
            [Action("click", {"x": 5, "y": 6}, "p")],
            [],
            [Action("type", {"text": "ok"}, "p")],
            [],
        ])
        s, backend = make_session(
            provider=provider, verifier=verifier, max_re_verifications=2)
        r = s.run_instruction("open the file")

        self.assertEqual(provider.calls, 4)
        self.assertEqual(len(verifier.calls), 2)
        self.assertEqual([c["attempts"] for c in verifier.calls], [1, 2])
        for call in verifier.calls:
            self.assertEqual(call["instruction"], "open the file")
            self.assertEqual(call["event_kinds"][-1], "planner-done")
            self.assertNotIn("planner-done", call["event_kinds"][:-1])
        self.assertIn("executed", verifier.calls[0]["event_kinds"])
        self.assertIn("executed", verifier.calls[1]["event_kinds"])

        # Feedback only reaches the planner-facing instruction on retry.
        self.assertEqual(provider.instructions[0], "open the file")
        self.assertEqual(provider.instructions[1], "open the file")
        self.assertIn("open the file", provider.instructions[2])
        self.assertIn("screen unchanged", provider.instructions[2])
        self.assertIn("Verifier rejected", provider.instructions[2])
        self.assertIn("screen unchanged", provider.instructions[3])
        self.assertEqual(r.instruction, "open the file")
        self.assertNotIn("Verifier", self.histories_join(provider))
        self.assertNotIn("Verifier", " ".join(s.history))
        self.assertNotIn("Verifier", " ".join(s.conversation))
        self.assertEqual(
            [a.split()[0] for a in r.executed], ["click", "type"])
        self.assertEqual(
            [a.kind for a in backend.executed], ["click", "type"])

        self.assertIs(r.verification, second)
        self.assertTrue(r.verified)
        self.assertEqual(r.verification_reason, "done visible")
        self.assertIsNone(r.stopped_by)
        self.assertEqual(kinds(r).count("verify"), 2)
        self.assertEqual(kinds(r).count("planner-done"), 1)
        verify_events = [e for e in r.events if e.kind == "verify"]
        self.assertIn("attempt 1: not verified", verify_events[0].text)
        self.assertIn("attempt 2: verified", verify_events[1].text)

    @staticmethod
    def histories_join(provider):
        return " ".join(" ".join(h) for h in provider.histories)

    def test_budget_exhausted_stops_unverified_without_planner_done(self):
        false = VerificationResult(
            verified=False, reason="not yet", confidence=0.1,
            backend="scripted")
        verifier = ScriptedVerifier([false, false, false])
        provider = ScriptedProvider([[], [], [], []])
        s, backend = make_session(
            provider=provider, verifier=verifier,
            max_re_verifications=1)
        r = s.run_instruction("finish the task")

        self.assertEqual(provider.calls, 2)
        # New no-progress fail-fast: after the allowed feedback retry
        # again returns no actions with an unchanged screen, stop without
        # paying for a second verifier call.
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual([c["attempts"] for c in verifier.calls], [1])
        self.assertEqual(r.stopped_by, "unverified")
        self.assertFalse(r.verified)
        self.assertIn("no progress after rejected verification",
                      r.verification_reason)
        self.assertIn("not yet", r.verification_reason)
        self.assertNotIn("planner-done", kinds(r))
        self.assertIn("unverified", kinds(r))
        self.assertEqual(r.executed, [])
        self.assertEqual(backend.executed, [])

        # Negative budgets clamp to zero; max=0 means one attempt only.
        self.assertEqual(
            SessionConfig(max_re_verifications=-5).max_re_verifications, 0)
        verifier2 = ScriptedVerifier([false, false])
        provider2 = ScriptedProvider([[], []])
        s2, _ = make_session(
            provider=provider2, verifier=verifier2,
            max_re_verifications=0)
        r2 = s2.run_instruction("finish")
        self.assertEqual(provider2.calls, 1)
        self.assertEqual(len(verifier2.calls), 1)
        self.assertEqual(r2.stopped_by, "unverified")
        self.assertNotIn("planner-done", kinds(r2))

    def test_verifier_exception_is_redacted_and_stops_immediately(self):
        secret = "sk-test-secret-1234567890"
        for exc_type in (VerificationError, RuntimeError):
            with self.subTest(exc_type=exc_type.__name__):
                verifier = ScriptedVerifier([
                    exc_type(f"upstream failed with key {secret}"),
                    VerificationResult(verified=True, reason="never"),
                ])
                provider = ScriptedProvider([[], []])
                s, backend = make_session(
                    provider=provider, verifier=verifier,
                    max_re_verifications=3)
                r = s.run_instruction("do the thing")

                self.assertEqual(len(verifier.calls), 1)
                self.assertEqual(provider.calls, 1)
                self.assertEqual(r.stopped_by, "unverified")
                self.assertFalse(r.verified)
                self.assertNotIn(secret, r.verification_reason)
                self.assertIn("[redacted]", r.verification_reason)
                self.assertNotIn("planner-done", kinds(r))
                errors = [e for e in r.events if e.kind == "verify-error"]
                self.assertEqual(len(errors), 1)
                self.assertNotIn(secret, errors[0].text)
                self.assertIn("[redacted]", errors[0].text)
                self.assertEqual(backend.executed, [])

    def test_disabled_verifier_preserves_existing_behavior(self):
        provider = ScriptedProvider([[]])
        s, _ = make_session(provider=provider, verifier=None)
        r = s.run_instruction("do nothing")
        self.assertIsNone(s.config.verifier)
        self.assertIsNone(r.verified)
        self.assertIsNone(r.verification)
        self.assertEqual(r.verification_reason, "")
        self.assertIsNone(r.stopped_by)
        self.assertEqual(kinds(r).count("planner-done"), 1)
        for kind in ("verify", "verify-error", "unverified"):
            self.assertNotIn(kind, kinds(r))

    def test_confidence_overflow_and_invalid_formatting_are_safe(self):
        for confidence in (10 ** 400, float("inf"), float("nan"),
                           "bogus", object(), True):
            with self.subTest(confidence=type(confidence).__name__):
                verdict = VerificationResult(
                    verified=True, reason="target visible",
                    confidence=confidence, backend="scripted")
                verifier = ScriptedVerifier([verdict])
                provider = ScriptedProvider([[]])
                s, _ = make_session(provider=provider, verifier=verifier)
                r = s.run_instruction("open the report")
                self.assertTrue(r.verified)
                self.assertIsNone(r.stopped_by)
                verify_ev = next(e for e in r.events if e.kind == "verify")
                self.assertIn("confidence ?", verify_ev.text)
                self.assertIn("target visible", verify_ev.text)

    def test_non_bool_verdict_is_error_and_never_accepted(self):
        cases = [
            ("string_false", SimpleNamespace(verified="false")),
            ("one", SimpleNamespace(verified=1)),
            ("dict", {}),
            ("none", None),
        ]
        for label, verdict in cases:
            with self.subTest(label=label):
                verifier = ScriptedVerifier([verdict])
                provider = ScriptedProvider([[], []])
                s, _ = make_session(
                    provider=provider, verifier=verifier,
                    max_re_verifications=3)
                r = s.run_instruction("do the thing")
                self.assertEqual(provider.calls, 1)
                self.assertEqual(len(verifier.calls), 1)
                self.assertFalse(r.verified)
                self.assertEqual(r.stopped_by, "unverified")
                self.assertIsNone(r.verification)
                self.assertIn("verify-error", kinds(r))
                self.assertNotIn("planner-done", kinds(r))
                self.assertNotIn("verify", kinds(r))

    def test_safe_reason_and_confidence_validation(self):
        verdict = SimpleNamespace(
            verified=True, reason=12345, confidence="not-a-number",
            backend="")
        verifier = ScriptedVerifier([verdict])
        provider = ScriptedProvider([[]])
        s, _ = make_session(provider=provider, verifier=verifier)
        r = s.run_instruction("do the thing")
        self.assertTrue(r.verified)
        self.assertEqual(r.verification_reason, "12345")
        verify_ev = next(e for e in r.events if e.kind == "verify")
        self.assertIn("12345", verify_ev.text)
        self.assertIn("confidence ?", verify_ev.text)
        self.assertIn("backend scripted", verify_ev.text)

    def test_stop_during_verifier_exception_wins_and_redacts(self):
        secret = "sk-stop-secret-1234567890"
        holder = {}

        def stop_then_raise(verifier, instruction, attempts):
            holder["session"].stop()
            raise VerificationError(f"boom with key {secret}")

        verifier = ScriptedVerifier([stop_then_raise])
        provider = ScriptedProvider([[]])
        s, _ = make_session(
            provider=provider, verifier=verifier, max_re_verifications=3)
        holder["session"] = s
        r = s.run_instruction("do the thing")
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(r.stopped_by, "stop")
        self.assertFalse(r.verified)
        self.assertIn("stopped", kinds(r))
        self.assertIn("verify-error", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertNotIn(secret, r.verification_reason)
        self.assertIn("[redacted]", r.verification_reason)
        errors = [e for e in r.events if e.kind == "verify-error"]
        self.assertNotIn(secret, errors[0].text)
        self.assertIn("[redacted]", errors[0].text)

    def test_stop_during_verifier_verdict_prevents_acceptance(self):
        holder = {}

        def stop_then_accept(verifier, instruction, attempts):
            holder["session"].stop()
            return VerificationResult(
                verified=True, reason="done", confidence=0.9,
                backend="scripted")

        verifier = ScriptedVerifier([stop_then_accept])
        provider = ScriptedProvider([[], []])
        s, _ = make_session(
            provider=provider, verifier=verifier, max_re_verifications=3)
        holder["session"] = s
        r = s.run_instruction("do the thing")
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(r.stopped_by, "stop")
        self.assertFalse(r.verified)
        self.assertIn("stopped", kinds(r))
        self.assertNotIn("planner-done", kinds(r))

    def test_dry_run_allowed_actions_never_verified_even_if_accepting(self):
        actions = [
            Action("speak", {"text": "hello"}, "p"),
            Action("annotate", {
                "x": 10, "y": 10, "radius": 20, "label": "hi"}, "p"),
            Action("overlay_text", {"text": "hello"}, "p"),
            Action("overlay_style", {
                "bg": "red", "fg": "white", "font_size": 12}, "p"),
        ]
        for action in actions:
            with self.subTest(kind=action.kind):
                verdict = VerificationResult(
                    verified=True, reason="looks done", confidence=0.9,
                    backend="scripted")
                verifier = ScriptedVerifier([verdict])
                provider = ScriptedProvider([[action], []])
                s, backend = make_session(
                    provider=provider, verifier=verifier,
                    mode="dry-run", instant_commands=False,
                    max_re_verifications=0)
                r = s.run_instruction(f"do {action.kind}")
                self.assertEqual(backend.executed, [])
                self.assertEqual(len(verifier.calls), 1)
                self.assertFalse(r.verified)
                self.assertEqual(r.stopped_by, "unverified")
                self.assertNotIn("planner-done", kinds(r))
                self.assertIn("dry-run", kinds(r))
                self.assertIn("dry-run", r.verification_reason.lower())
                self.assertIn("executed", kinds(r))
                self.assertIn("dry-run", verifier.calls[0]["event_kinds"])
                self.assertEqual(len(r.would_execute), 0)

    def test_dry_run_openai_payload_shows_preview_context(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {"choices": [{"message": {"content": json.dumps(
                {"verified": True, "reason": "screen looks done",
                 "confidence": 0.9})}}]}

        verifier = OpenAICompatibleVerifier("test-key", transport=transport)
        provider = ScriptedProvider([
            [Action("click", {"x": 5, "y": 6}, "p")], []])
        s, backend = make_session(
            provider=provider, verifier=verifier, mode="dry-run",
            instant_commands=False, max_re_verifications=0)
        r = s.run_instruction("click the button")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.would_execute, ["click x=5 y=6"])
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertNotIn("planner-done", kinds(r))
        self.assertIn("dry-run", r.verification_reason.lower())

        content = captured["payload"]["messages"][1]["content"]
        text = content[0]["text"] if isinstance(content, list) else content
        executed_section, sep, rest = text.partition(
            "Dry-run previewed actions (NOT executed; no desktop input sent):")
        self.assertTrue(sep)
        self.assertNotIn("click x=5 y=6", executed_section)
        self.assertIn("click x=5 y=6", rest)
        self.assertIn("dry-run:", text)
        self.assertIn("Preview/failure events", text)
        self.assertIn("Mode context: dry-run preview", text)
        self.assertIn("Planner reported done", text)

    def test_overlay_and_speak_emit_executed_but_heuristic_needs_visual_confirmation(self):
        actions = [
            Action("speak", {"text": "hello"}, "p"),
            Action("annotate", {
                "x": 10, "y": 10, "radius": 20, "label": "hi"}, "p"),
            Action("overlay_text", {"text": "hello"}, "p"),
            Action("overlay_style", {
                "bg": "red", "fg": "white", "font_size": 12}, "p"),
        ]
        for action in actions:
            with self.subTest(kind=action.kind):
                verifier = HeuristicVerifier()
                provider = ScriptedProvider([[action], []])
                s, backend = make_session(
                    provider=provider, verifier=verifier,
                    instant_commands=False, max_re_verifications=0)
                r = s.run_instruction(f"do {action.kind}")
                self.assertEqual(backend.executed, [])
                executed = [e for e in r.events if e.kind == "executed"]
                self.assertEqual(len(executed), 1)
                self.assertEqual(executed[0].action, action.describe())
                self.assertTrue(executed[0].text.startswith("risk="))
                self.assertFalse(r.verified)
                self.assertEqual(r.stopped_by, "unverified")
                self.assertIn("not visually confirmed", (r.verification_reason or "").lower())

    def test_steer_pending_before_verify_applies_steer_instead(self):
        verdict = VerificationResult(
            verified=True, reason="done", confidence=0.8, backend="scripted")
        verifier = ScriptedVerifier([verdict])

        class SteerProvider:
            name = "steer"
            def __init__(self):
                self.session = None
                self.instructions = []
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                self.instructions.append(instruction)
                if self.calls == 1:
                    self.session.queue_steer("type hello")
                    return []
                if self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "steer")]
                return []

        provider = SteerProvider()
        s, _backend = make_session(provider=provider, verifier=verifier)
        provider.session = s
        r = s.run_instruction("original task")

        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual(r.instruction, "original task")
        self.assertEqual(len(verifier.calls), 1)
        # Verification only ran for the final steered task completion.
        self.assertEqual(provider.calls, 3)
        self.assertIn("type hello", provider.instructions[1])
        self.assertEqual(kinds(r).count("planner-done"), 1)


class TestInstantVerification(unittest.TestCase):
    def test_instant_verified_accept(self):
        verdict = VerificationResult(
            verified=True, reason="scrolled", confidence=0.8,
            backend="scripted")
        verifier = ScriptedVerifier([verdict])
        provider = ScriptedProvider([])
        s, backend = make_session(
            provider=provider, verifier=verifier, instant_commands=True)
        r = s.run_instruction("scroll down")

        self.assertEqual(provider.calls, 0)
        self.assertEqual([a.kind for a in backend.executed], ["scroll"])
        self.assertTrue(r.verified)
        self.assertIs(r.verification, verdict)
        self.assertIsNone(r.stopped_by)
        self.assertEqual(kinds(r).count("verify"), 1)
        done = [e for e in r.events if e.kind == "planner-done"]
        self.assertEqual(len(done), 1)
        self.assertIn("instant command completed", done[0].text)

    def test_instant_rejected_retries_via_planner_without_rematch(self):
        reject = VerificationResult(
            verified=False, reason="scroll did not move", confidence=0.2,
            backend="scripted")
        accept = VerificationResult(
            verified=True, reason="now moved", confidence=0.9,
            backend="scripted")
        verifier = ScriptedVerifier([reject, accept])
        provider = ScriptedProvider([[]])
        s, backend = make_session(
            provider=provider, verifier=verifier, instant_commands=True)
        r = s.run_instruction("scroll down")

        self.assertEqual(provider.calls, 1)
        self.assertIn("scroll down", provider.instructions[0])
        self.assertIn("scroll did not move", provider.instructions[0])
        self.assertIn("Verifier rejected", provider.instructions[0])
        self.assertEqual([a.kind for a in backend.executed], ["scroll"])
        self.assertEqual(len(verifier.calls), 2)
        self.assertEqual([c["attempts"] for c in verifier.calls], [1, 2])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        self.assertEqual(kinds(r).count("planner-done"), 1)
        self.assertEqual(r.instruction, "scroll down")

    def test_instant_blocked_denied_guide_dry_run_no_planner_done(self):
        class NeverCalledProvider:
            name = "never"
            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                return []

        # Blocked by the safety guard.
        verifier = ScriptedVerifier([])
        provider = NeverCalledProvider()
        s, backend = make_session(
            provider=provider, verifier=verifier, instant_commands=True)
        r = s.run_instruction('type "rm -rf /"')
        self.assertEqual(provider.calls, 0)
        self.assertEqual(verifier.calls, [])
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.stopped_by, "blocked")
        self.assertIn("blocked", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertTrue(r.blocked)

        # Denied by the guard's permission policy.
        verifier = ScriptedVerifier([])
        provider = NeverCalledProvider()
        s, backend = make_session(
            provider=provider, guard=DenyAllGuard(),
            verifier=verifier, instant_commands=True)
        r = s.run_instruction("scroll down")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(verifier.calls, [])
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.stopped_by, "denied")
        self.assertIn("denied-risky", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertTrue(r.denied)

        # Guide mode instant refusal: no confirmer, no planner-done, no model.
        guard = CountingGuard()
        verifier = ScriptedVerifier([])
        provider = NeverCalledProvider()
        s, backend = make_session(
            provider=provider, guard=guard, verifier=verifier,
            instant_commands=True, mode="guide")
        r = s.run_instruction("scroll down")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(verifier.calls, [])
        self.assertEqual(backend.executed, [])
        self.assertEqual(guard.authorize_calls, 0)
        self.assertEqual(guard.confirm_calls, 0)
        self.assertEqual(r.stopped_by, "blocked")
        self.assertIn("guide-refused", kinds(r))
        self.assertNotIn("denied-risky", kinds(r))
        self.assertNotIn("planner-done", kinds(r))

        # Dry-run instant preview: no stop reason, no planner-done, no verify.
        guard = CountingGuard()
        verifier = ScriptedVerifier([])
        provider = NeverCalledProvider()
        s, backend = make_session(
            provider=provider, guard=guard, verifier=verifier,
            instant_commands=True, mode="dry-run")
        r = s.run_instruction("scroll down")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(verifier.calls, [])
        self.assertEqual(backend.executed, [])
        self.assertEqual(guard.authorize_calls, 0)
        self.assertEqual(guard.confirm_calls, 0)
        self.assertIsNone(r.stopped_by)
        self.assertIn("dry-run", kinds(r))
        self.assertNotIn("denied-risky", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertEqual(len(r.would_execute), 1)

    def test_dry_run_preview_is_not_heuristic_completion_evidence(self):
        provider = ScriptedProvider([
            [Action("click", {"x": 5, "y": 6}, "p")], []])
        verifier = HeuristicVerifier()
        s, backend = make_session(
            provider=provider, verifier=verifier, mode="dry-run",
            instant_commands=False, max_re_verifications=0)
        r = s.run_instruction("click the button")

        self.assertEqual(provider.calls, 2)
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.would_execute, ["click x=5 y=6"])
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertIn("dry-run", r.verification_reason)
        self.assertNotIn("planner-done", kinds(r))
        self.assertIn("unverified", kinds(r))


class TestAudioVerificationAndModes(unittest.TestCase):
    def test_audio_verified_accept_no_actions_and_after_action(self):
        verdict = VerificationResult(
            verified=True, reason="done", confidence=0.8, backend="scripted")
        # After-action completion claim.
        verifier = ScriptedVerifier([verdict])
        provider = AudioProvider([Action("click", {"x": 7, "y": 8}, "a")])
        s, backend = make_session(provider=provider, verifier=verifier)
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(verifier.calls[0]["attempts"], 1)
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertTrue(r.verified)
        self.assertIs(r.verification, verdict)
        self.assertIsNone(r.stopped_by)
        done = [e for e in r.events if e.kind == "planner-done"]
        self.assertEqual(len(done), 1)
        self.assertIn("audio action completed", done[0].text)

        # No-actions completion claim.
        verifier2 = ScriptedVerifier([verdict])
        provider2 = AudioProvider([])
        s2, _ = make_session(provider=provider2, verifier=verifier2)
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual(len(verifier2.calls), 1)
        self.assertTrue(r2.verified)
        self.assertIsNone(r2.stopped_by)
        done2 = [e for e in r2.events if e.kind == "planner-done"]
        self.assertEqual(len(done2), 1)
        self.assertIn("provider returned no actions for audio", done2[0].text)

    def test_audio_rejected_and_error_single_attempt_unverified(self):
        reject = VerificationResult(
            verified=False, reason="not done", confidence=0.1,
            backend="scripted")
        verifier = ScriptedVerifier([reject, reject])
        provider = AudioProvider([Action("click", {"x": 7, "y": 8}, "a")])
        s, backend = make_session(provider=provider, verifier=verifier)
        r = s.run_audio_instruction([b"\x01"])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(verifier.calls[0]["attempts"], 1)
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertIn("unverified", kinds(r))
        self.assertNotIn("planner-done", kinds(r))

        # No-actions rejection is also single attempt unverified.
        provider2 = AudioProvider([])
        s2, _ = make_session(provider=provider2, verifier=verifier)
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual(len(verifier.calls), 2)
        self.assertEqual(provider2.calls, 1)
        self.assertFalse(r2.verified)
        self.assertEqual(r2.stopped_by, "unverified")
        self.assertNotIn("planner-done", kinds(r2))

        # Verifier exception: redacted, verify-error, stopped unverified.
        secret = "sk-audio-secret-1234567890"
        verifier3 = ScriptedVerifier([
            VerificationError(f"boom {secret}"),
        ])
        provider3 = AudioProvider([])
        s3, _ = make_session(provider=provider3, verifier=verifier3)
        r3 = s3.run_audio_instruction([b"\x01"])
        self.assertEqual(len(verifier3.calls), 1)
        self.assertFalse(r3.verified)
        self.assertEqual(r3.stopped_by, "unverified")
        self.assertNotIn(secret, r3.verification_reason)
        self.assertIn("[redacted]", r3.verification_reason)
        self.assertIn("verify-error", kinds(r3))
        self.assertNotIn("planner-done", kinds(r3))

    def test_audio_guide_and_dry_run_never_invoke_confirmer(self):
        action = Action("send_message", {"text": "hi"}, "a")
        for mode in ("guide", "dry-run"):
            with self.subTest(mode=mode):
                guard = CountingGuard()
                verifier = ScriptedVerifier([])
                provider = AudioProvider([action])
                s, backend = make_session(
                    provider=provider, guard=guard, verifier=verifier,
                    mode=mode)
                r = s.run_audio_instruction([b"\x01"])
                self.assertEqual(guard.authorize_calls, 0)
                self.assertEqual(guard.confirm_calls, 0)
                self.assertEqual(verifier.calls, [])
                self.assertEqual(backend.executed, [])
                self.assertEqual(r.denied, [])
                kinds_r = kinds(r)
                self.assertNotIn("denied-risky", kinds_r)
                self.assertNotIn("planner-done", kinds_r)
                if mode == "guide":
                    self.assertIn("guide-refused", kinds_r)
                    self.assertEqual(len(r.blocked), 1)
                else:
                    self.assertIn("dry-run", kinds_r)
                    self.assertEqual(r.would_execute, [action.describe()])

    def test_audio_dry_run_allowed_action_never_verified(self):
        verdict = VerificationResult(
            verified=True, reason="done", confidence=0.9, backend="scripted")
        verifier = ScriptedVerifier([verdict])
        action = Action("speak", {"text": "hello"}, "a")
        provider = AudioProvider([action])
        s, backend = make_session(
            provider=provider, verifier=verifier, mode="dry-run")
        r = s.run_audio_instruction([b"\x01"])
        self.assertEqual(backend.executed, [])
        self.assertEqual(len(verifier.calls), 1)
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertNotIn("planner-done", kinds(r))
        self.assertIn("dry-run", kinds(r))
        self.assertIn("executed", kinds(r))
        self.assertIn("dry-run", r.verification_reason.lower())

        # No-actions completion in dry-run also cannot be verified.
        verifier2 = ScriptedVerifier([verdict])
        provider2 = AudioProvider([])
        s2, _ = make_session(
            provider=provider2, verifier=verifier2, mode="dry-run")
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual(len(verifier2.calls), 1)
        self.assertFalse(r2.verified)
        self.assertEqual(r2.stopped_by, "unverified")
        self.assertNotIn("planner-done", kinds(r2))
        self.assertIn("dry-run", r2.verification_reason.lower())

    def test_audio_executed_event_but_heuristic_needs_visual_confirmation(self):
        action = Action("speak", {"text": "hello"}, "a")
        provider = AudioProvider([action])
        s, backend = make_session(
            provider=provider, verifier=HeuristicVerifier(),
            max_re_verifications=0)
        r = s.run_audio_instruction([b"\x01"])
        self.assertEqual(backend.executed, [])
        executed = [e for e in r.events if e.kind == "executed"]
        self.assertEqual(len(executed), 1)
        self.assertEqual(executed[0].action, action.describe())
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertIn("not visually confirmed", (r.verification_reason or "").lower())

    def test_audio_pending_steer_defers_verification(self):
        class SteerAudioProvider:
            name = "steer-audio"

            def __init__(self, actions):
                self.session = None
                self.actions = list(actions)
                self.calls = 0

            def plan_from_audio(self, chunks, frame, history):
                self.calls += 1
                self.session.queue_steer("new task")
                return list(self.actions)

        verdict = VerificationResult(
            verified=True, reason="done", confidence=0.9, backend="scripted")

        # No actions: queued steer defers verification and stays queued.
        verifier = ScriptedVerifier([verdict])
        provider = SteerAudioProvider([])
        s, backend = make_session(provider=provider, verifier=verifier)
        provider.session = s
        r = s.run_audio_instruction([b"\x01"])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(verifier.calls, [])
        self.assertEqual(r.stopped_by, "steered")
        self.assertNotEqual(r.verified, True)
        self.assertIn("steered", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertTrue(s._steer_pending())

        # Post-action: the action happened, but verification is deferred.
        verifier2 = ScriptedVerifier([verdict])
        provider2 = SteerAudioProvider([Action("click", {"x": 7, "y": 8}, "a")])
        s2, backend2 = make_session(provider=provider2, verifier=verifier2)
        provider2.session = s2
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual([a.kind for a in backend2.executed], ["click"])
        self.assertEqual(verifier2.calls, [])
        self.assertEqual(r2.stopped_by, "steered")
        self.assertNotEqual(r2.verified, True)
        self.assertIn("steered", kinds(r2))
        self.assertIn("executed", kinds(r2))
        self.assertNotIn("planner-done", kinds(r2))
        self.assertTrue(s2._steer_pending())

    def test_audio_stop_during_verification_and_before_planning(self):
        holder = {}

        def stop_then_accept(verifier, instruction, attempts):
            holder["session"].stop()
            return VerificationResult(
                verified=True, reason="done", confidence=0.9,
                backend="scripted")

        verifier = ScriptedVerifier([stop_then_accept])
        provider = AudioProvider([Action("click", {"x": 7, "y": 8}, "a")])
        s, backend = make_session(provider=provider, verifier=verifier)
        holder["session"] = s
        r = s.run_audio_instruction([b"\x01"])
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertEqual(r.stopped_by, "stop")
        self.assertIn("stopped", kinds(r))
        self.assertNotIn("planner-done", kinds(r))

        # Stop before planning prevents the provider call and any action.
        provider2 = AudioProvider([Action("click", {"x": 1, "y": 1}, "a")])
        s2, backend2 = make_session(provider=provider2)
        s2.stop()
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual(provider2.calls, 0)
        self.assertEqual(backend2.executed, [])
        self.assertEqual(r2.stopped_by, "stop")
        self.assertIn("stopped", kinds(r2))


class TestStopAndModes(unittest.TestCase):
    def test_stop_breaks_hung_text_plan_join(self):
        started = threading.Event()

        class HungProvider:
            name = "hung"
            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                started.set()
                time.sleep(0.8)
                return [Action("click", {"x": 1, "y": 1}, "hung")]

        provider = HungProvider()
        s, backend = make_session(provider=provider, instant_commands=False)

        def stopper():
            if started.wait(0.5):
                time.sleep(0.03)
                s.stop()

        t = threading.Thread(target=stopper, daemon=True)
        t.start()
        t0 = time.monotonic()
        r = s.run_instruction("click quickly")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.4, f"stop join took {elapsed:.2f}s")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(r.stopped_by, "stop")
        self.assertIn("stopped", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.executed, [])

    def test_stop_breaks_hung_audio_plan_join(self):
        started = threading.Event()

        class HungAudioProvider:
            name = "hung-audio"
            def __init__(self):
                self.calls = 0

            def plan_from_audio(self, chunks, frame, history):
                self.calls += 1
                started.set()
                time.sleep(0.8)
                return [Action("click", {"x": 1, "y": 1}, "hung")]

        provider = HungAudioProvider()
        s, backend = make_session(provider=provider)

        def stopper():
            if started.wait(0.5):
                time.sleep(0.03)
                s.stop()

        t = threading.Thread(target=stopper, daemon=True)
        t.start()
        t0 = time.monotonic()
        r = s.run_audio_instruction([b"\x01"])
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.4, f"stop audio join took {elapsed:.2f}s")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(r.stopped_by, "stop")
        self.assertIn("stopped", kinds(r))
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.executed, [])

    def test_stop_after_approval_prevents_execution_text_and_audio(self):
        holder = {}

        def stop_on_confirm(action):
            holder["session"].stop()
            return True

        action = Action("send_message", {"text": "hi"}, "p")

        guard = SafetyGuard(confirmer=stop_on_confirm)
        provider = ScriptedProvider([[action], []])
        s, backend = make_session(
            provider=provider, guard=guard, instant_commands=False)
        holder["session"] = s
        r = s.run_instruction("send the message")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.executed, [])
        self.assertEqual(r.denied, [])
        self.assertEqual(r.stopped_by, "stop")
        self.assertIn("stopped", kinds(r))
        self.assertNotIn("planner-done", kinds(r))
        self.assertEqual(s.history, [])

        guard2 = SafetyGuard(confirmer=stop_on_confirm)
        provider2 = AudioProvider([action])
        s2, backend2 = make_session(provider=provider2, guard=guard2)
        holder["session"] = s2
        r2 = s2.run_audio_instruction([b"\x01"])
        self.assertEqual(backend2.executed, [])
        self.assertEqual(r2.executed, [])
        self.assertEqual(r2.stopped_by, "stop")
        self.assertIn("stopped", kinds(r2))
        self.assertNotIn("planner-done", kinds(r2))

    def test_main_guide_and_dry_run_never_invoke_confirmer(self):
        action = Action("send_message", {"text": "hi"}, "p")
        for mode in ("guide", "dry-run"):
            with self.subTest(mode=mode):
                guard = CountingGuard()
                provider = ScriptedProvider([[action], []])
                s, backend = make_session(
                    provider=provider, guard=guard,
                    mode=mode, instant_commands=False)
                r = s.run_instruction("send the message")
                self.assertEqual(guard.authorize_calls, 0)
                self.assertEqual(guard.confirm_calls, 0)
                self.assertEqual(backend.executed, [])
                self.assertEqual(r.denied, [])
                self.assertNotIn("denied-risky", kinds(r))
                if mode == "guide":
                    self.assertIn("guide-refused", kinds(r))
                    self.assertEqual(len(r.blocked), 1)
                else:
                    self.assertIn("dry-run", kinds(r))
                    self.assertEqual(r.would_execute, [action.describe()])

    def test_set_mode_rejected_while_running_and_syncs_hint_on_success(self):
        class HintProvider:
            name = "hint"
            def __init__(self):
                self.mode_hint = ""

            def plan(self, instruction, frame, history):
                return []

        provider = HintProvider()
        s = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(),
            provider, overlay=HeadlessOverlay(),
            config=SessionConfig(instant_commands=False))
        provider.mode_hint = "unchanged"
        s.state = "running"
        with self.assertRaisesRegex(
                ValueError, "Cannot change mode while a task is running"):
            s.set_mode("guide")
        self.assertEqual(s.config.mode, "drive")
        self.assertEqual(provider.mode_hint, "unchanged")
        # Mode validation happens before the running check.
        with self.assertRaisesRegex(ValueError, "unknown mode"):
            s.set_mode("bogus")
        self.assertEqual(s.config.mode, "drive")
        self.assertEqual(provider.mode_hint, "unchanged")

        s.state = "idle"
        self.assertEqual(s.set_mode("guide"), "guide")
        self.assertEqual(s.config.mode, "guide")
        self.assertIn("Mode: guide", provider.mode_hint)
        self.assertEqual(s.set_mode("drive"), "drive")
        self.assertEqual(provider.mode_hint, "")

    def test_step_acted_only_for_desktop_actions_requests_frame(self):
        original_request = FrameProducer.request_frame

        cases = [
            ("click", [Action("click", {"x": 5, "y": 6}, "p")], "drive", 1),
            ("open_url", [Action("open_url",
                                 {"url": "https://www.youtube.com"}, "p")],
             "drive", 1),
            ("speak", [Action("speak", {"text": "hi"}, "p")], "drive", 0),
            ("annotate", [Action("annotate", {
                "x": 10, "y": 10, "radius": 20, "label": "hi"}, "p")],
             "drive", 0),
            ("overlay_style", [Action("overlay_style", {
                "bg": "red", "fg": "white", "font_size": 12}, "p")],
             "drive", 0),
            ("wait", [Action("wait", {}, "p")], "drive", 0),
            ("dry-run", [Action("click", {"x": 5, "y": 6}, "p")],
             "dry-run", 0),
            ("guide", [Action("click", {"x": 5, "y": 6}, "p")],
             "guide", 0),
        ]
        for label, actions, mode, expected in cases:
            with self.subTest(case=label):
                calls = []

                def spy(producer):
                    calls.append(1)
                    return original_request(producer)

                provider = ScriptedProvider([actions, []])
                with mock.patch.object(
                        FrameProducer, "request_frame", spy):
                    s, backend = make_session(
                        provider=provider, mode=mode, fps=1.0,
                        frame_wait_timeout=0.05, post_action_settle_s=0.05,
                        instant_commands=False)
                    r = s.run_instruction(f"do {label}")
                self.assertEqual(
                    len(calls), expected,
                    f"{label}: request_frame calls {len(calls)} != {expected}")
                if label in ("click", "open_url"):
                    self.assertEqual(len(backend.executed), 1)
                    self.assertEqual(len(r.executed), 1)
                else:
                    self.assertEqual(backend.executed, [])
                    if label in ("dry-run", "guide"):
                        self.assertEqual(r.executed, [])

    def test_provider_clear_caches_called_at_end(self):
        class CacheProvider:
            name = "cache"
            def __init__(self):
                self.cleared = 0
                self.calls = 0

            def clear_caches(self):
                self.cleared += 1

            def plan(self, instruction, frame, history):
                self.calls += 1
                return []

            def plan_from_audio(self, chunks, frame, history):
                self.calls += 1
                return []

        provider = CacheProvider()
        s, _ = make_session(provider=provider)
        s.run_instruction("anything")
        self.assertEqual(provider.cleared, 1)
        s.run_audio_instruction([b"\x01"])
        self.assertEqual(provider.cleared, 2)

        class BrokenCacheProvider(CacheProvider):
            def clear_caches(self):
                raise RuntimeError("cache clear failed")

        provider2 = BrokenCacheProvider()
        s2, _ = make_session(provider=provider2)
        r2 = s2.run_instruction("anything")
        self.assertIsNone(r2.stopped_by)

        # A provider without the hook is harmless.
        provider3 = ScriptedProvider([[]])
        self.assertFalse(hasattr(provider3, "clear_caches"))
        s3, _ = make_session(provider=provider3)
        self.assertIsNone(s3.run_instruction("anything").stopped_by)

    def test_provider_clear_caches_property_raising_leaves_result_intact(self):
        class PropertyRaisingProvider:
            name = "prop-raise"

            def __init__(self):
                self.calls = 0

            @property
            def clear_caches(self):
                raise RuntimeError("cache property failed")

            def plan(self, instruction, frame, history):
                self.calls += 1
                return []

            def plan_from_audio(self, chunks, frame, history):
                self.calls += 1
                return []

        provider = PropertyRaisingProvider()
        s, _ = make_session(provider=provider)
        r = s.run_instruction("finish text task")
        self.assertEqual(r.instruction, "finish text task")
        self.assertIsNone(r.stopped_by)
        self.assertIn("planner-done", kinds(r))
        r2 = s.run_audio_instruction([b"\x01"])
        self.assertEqual(r2.instruction, "<audio>")
        self.assertIsNone(r2.stopped_by)
        self.assertIn("planner-done", kinds(r2))


if __name__ == "__main__":
    unittest.main()
