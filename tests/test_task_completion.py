import unittest

from openskydive.actions import Action
from openskydive.frames import BackendUnavailable, SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import PlannedHybridProvider
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.verify import HeuristicVerifier, VerificationResult


class RecordingVerifier:
    name = "recording"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def verify(self, instruction, frame=None, history=None,
               result_events=None, attempts=1):
        self.calls.append({
            "instruction": instruction,
            "history": list(history or []),
            "events": list(result_events or []),
            "attempts": attempts,
        })
        if not self.outcomes:
            return VerificationResult(
                verified=True, reason="accepted", confidence=0.9,
                backend=self.name)
        item = self.outcomes.pop(0)
        return item


def _session(provider, verifier=None, backend=None, **cfg):
    cfg.setdefault("fps", 50)
    cfg.setdefault("frame_wait_timeout", 0.05)
    cfg.setdefault("post_action_settle_s", 0.0)
    cfg.setdefault("instant_commands", False)
    cfg.setdefault("verifier", verifier)
    backend = backend or SyntheticInputBackend()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(**cfg))
    return session, backend


class TestTaskPersistenceAndRetry(unittest.TestCase):
    def test_provider_empty_then_alternative_after_feedback(self):
        class FeedbackProvider:
            name = "feedback"

            def __init__(self):
                self.calls = 0
                self.instructions = []
                self.histories = []

            def plan(self, instruction, frame, history):
                self.calls += 1
                self.instructions.append(instruction)
                self.histories.append(list(history))
                if self.calls == 1:
                    return []
                if self.calls == 2:
                    return [Action("type", {"text": "alternative"}, "p")]
                return []

        verifier = RecordingVerifier([
            VerificationResult(verified=False, reason="empty plan not done",
                               confidence=0.1, backend="recording"),
            VerificationResult(verified=True, reason="alternative worked",
                               confidence=0.9, backend="recording"),
        ])
        provider = FeedbackProvider()
        s, backend = _session(provider, verifier=verifier,
                              max_re_verifications=2)
        r = s.run_instruction("finish the task")

        self.assertEqual(provider.calls, 3)
        self.assertIn("Verifier rejected", provider.instructions[1])
        self.assertIn("empty plan not done", provider.instructions[1])
        self.assertEqual([a.kind for a in backend.executed], ["type"])
        self.assertEqual(r.executed, ["type text='alternative'"])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        self.assertEqual([e.kind for e in r.events].count("planner-done"), 1)

    def test_planned_hybrid_replans_after_verifier_feedback(self):
        class FakePlanLLM:
            name = "fake-plan"

            def __init__(self):
                self.instructions = []

            def plan_task(self, instruction, frame, history):
                self.instructions.append(instruction)
                if len(self.instructions) == 1:
                    return [Action("click", {"x": 10, "y": 10}, "plan")]
                return [Action("click", {"x": 20, "y": 20}, "plan")]

            def clear_caches(self):
                pass

        llm = FakePlanLLM()
        provider = PlannedHybridProvider(llm=llm)
        verifier = RecordingVerifier([
            VerificationResult(verified=False, reason="wrong target",
                               confidence=0.2, backend="recording"),
            VerificationResult(verified=True, reason="right target",
                               confidence=0.9, backend="recording"),
        ])
        s, backend = _session(provider, verifier=verifier,
                              max_re_verifications=2)
        r = s.run_instruction("open the target")

        self.assertEqual(len(llm.instructions), 2)
        self.assertEqual(llm.instructions[0], "open the target")
        self.assertIn("Verifier rejected", llm.instructions[1])
        self.assertIn("wrong target", llm.instructions[1])
        self.assertEqual([a.describe() for a in backend.executed],
                         ["click x=10 y=10", "click x=20 y=20"])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        self.assertEqual([e.kind for e in r.events].count("planner-done"), 1)


class TestBrowserWorkflowAndFailureCompletion(unittest.TestCase):
    BROWSE_TASK = "Open Chrome, navigate to YouTube and play video"

    def test_youtube_workflow_failure_context_open_url_and_play_retry(self):
        class FailingChromeBackend(SyntheticInputBackend):
            def open_app(self, app):
                raise BackendUnavailable(
                    f"gtk-launch: no such application {app!r}")

        class YouTubeProvider:
            name = "youtube-script"

            def __init__(self):
                self.calls = 0
                self.instructions = []
                self.histories = []

            def plan(self, instruction, frame, history):
                self.calls += 1
                self.instructions.append(instruction)
                self.histories.append(list(history))
                if self.calls == 1:
                    return [Action("open_app", {"app": "Chrome"}, "p")]
                if self.calls == 2:
                    return [Action("open_url",
                                   {"url": "https://www.youtube.com"}, "p")]
                if self.calls == 3:
                    return []  # premature "just opened it" claim
                if self.calls == 4:
                    return [Action("click", {"x": 100, "y": 100}, "p")]
                return []

        provider = YouTubeProvider()
        verifier = RecordingVerifier([
            VerificationResult(
                verified=False,
                reason="YouTube opened but the video is not playing yet",
                confidence=0.2, backend="recording"),
            VerificationResult(
                verified=True, reason="video is playing", confidence=0.9,
                backend="recording"),
        ])
        backend = FailingChromeBackend()
        s, _ = _session(provider, verifier=verifier, backend=backend,
                        max_re_verifications=2)
        r = s.run_instruction(self.BROWSE_TASK)

        # Failed app launch is recorded as a failure marker in planner
        # context and never as a successfully executed action.
        self.assertTrue(any(
            h.startswith("FAILED: open_app app='Chrome'")
            and "gtk-launch: no such application 'Chrome'" in h
            for h in provider.histories[1]))
        self.assertEqual(r.blocked, ["open_app app='Chrome'"])
        self.assertIn("action-failed", [e.kind for e in r.events])
        self.assertEqual(
            [a.describe() for a in backend.executed],
            ["open_url url='https://www.youtube.com'",
             "click x=100 y=100"])
        self.assertEqual(
            [a.split()[0] for a in r.executed], ["open_url", "click"])

        # Opening the site alone is not accepted as completion; feedback
        # drives a fresh planner call and the click is executed.
        self.assertEqual(len(verifier.calls), 2)
        self.assertIn("video is not playing yet",
                      provider.instructions[3])
        self.assertIn("Verifier rejected", provider.instructions[3])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        self.assertEqual([e.kind for e in r.events].count("planner-done"), 1)

    def test_action_failed_then_provider_done_is_not_completed_by_heuristic(self):
        class FailingBackend(SyntheticInputBackend):
            def open_app(self, app):
                raise BackendUnavailable("gtk-launch failed for Chrome")

        class FailThenDoneProvider:
            name = "fail-then-done"

            def __init__(self):
                self.calls = 0
                self.histories = []

            def plan(self, instruction, frame, history):
                self.calls += 1
                self.histories.append(list(history))
                if self.calls == 1:
                    return [Action("open_app", {"app": "Chrome"}, "p")]
                return []

        provider = FailThenDoneProvider()
        s, backend = _session(provider, verifier=HeuristicVerifier(),
                              backend=FailingBackend(),
                              max_re_verifications=0)
        r = s.run_instruction(self.BROWSE_TASK)
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        self.assertNotIn("planner-done", [e.kind for e in r.events])
        self.assertIn("action-failed", r.verification_reason)
        self.assertEqual(backend.executed, [])
        self.assertTrue(any(
            h.startswith("FAILED: open_app app='Chrome'")
            for h in provider.histories[1]))

        # With verification disabled, preserve the existing behavior (the
        # planner-done claim is emitted without a verifier).
        provider2 = FailThenDoneProvider()
        s2, backend2 = _session(provider2, verifier=None,
                                backend=FailingBackend())
        r2 = s2.run_instruction(self.BROWSE_TASK)
        self.assertEqual(r2.stopped_by, None)
        self.assertIn("planner-done", [e.kind for e in r2.events])
        self.assertEqual(backend2.executed, [])


if __name__ == "__main__":
    unittest.main()
