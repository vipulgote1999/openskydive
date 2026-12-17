import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from openskydive.actions import Action
from openskydive.frames import Frame, SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard, allowing_confirmer
from openskydive.session import AgentSession, EscEscDetector, SessionConfig
from openskydive.verify import VerificationResult


def make_session(guard=None, provider=None, **cfg):
    backend = SyntheticInputBackend()
    cfg.setdefault("fps", 50)
    cfg.setdefault("takeover_pause_timeout", 0.15)
    cfg.setdefault("frame_wait_timeout", 0.1)
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider or MockProvider(),
        guard=guard or SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(**cfg))
    return session, backend


class StubProvider:
    name = "stub"

    def __init__(self, actions):
        self.actions = actions

    def plan(self, instruction, frame, history):
        # Step contract: return only the first not-yet-seen action.
        remaining = [a for a in self.actions if a.describe() not in history]
        return remaining[:1]


class TestCompletionSettle(unittest.TestCase):
    def test_navigation_actions_get_long_settle(self):
        from openskydive.session import _completion_settle_seconds
        for action in (
                Action("open_url", {"url": "https://example.com"}),
                Action("open_app", {"app": "Google Chrome"}),
                Action("activate_window", {"title": "Chrome"})):
            self.assertEqual(_completion_settle_seconds([action]), 3.5)

    def test_typed_url_or_query_then_return_gets_long_settle(self):
        from openskydive.session import _completion_settle_seconds
        for keys in (["Return"], ["enter"], ["KP_Enter"]):
            actions = [
                Action("key", {"keys": ["ctrl", "l"]}),
                Action("type", {"text": "https://en.wikipedia.org"}),
                Action("key", {"keys": keys}),
            ]
            self.assertEqual(_completion_settle_seconds(actions), 3.5,
                             keys)
        search = [
            Action("click", {"x": 560, "y": 184}),
            Action("type", {"text": "Excalidraw"}),
            Action("key", {"keys": ["Return"]}),
        ]
        self.assertEqual(_completion_settle_seconds(search), 3.5)

    def test_non_navigation_completion_keeps_short_settle(self):
        from openskydive.session import _completion_settle_seconds
        self.assertEqual(_completion_settle_seconds([
            Action("click", {"x": 10, "y": 10}),
        ]), 0.35)
        self.assertEqual(_completion_settle_seconds([
            Action("type", {"text": "hello"}),
            Action("key", {"keys": ["Tab"]}),
        ]), 0.35)
        self.assertEqual(_completion_settle_seconds([]), 0.35)

    def test_session_uses_navigation_settle_before_verification(self):
        from openskydive.session import _completion_settle_seconds
        from openskydive.verify import VerificationResult

        actions = [
            Action("type", {"text": "https://en.wikipedia.org"}),
            Action("key", {"keys": ["Return"]}),
        ]

        class Provider:
            name = "stub"
            def plan(self, instruction, frame, history):
                left = [a for a in actions
                        if a.describe() not in history]
                return left[:1]

        class Verifier:
            name = "fake"
            backend = "fake"
            def verify(self, *a, **k):
                return VerificationResult(verified=True, reason="ok",
                                          confidence=0.99, backend="fake")

        s, _backend = make_session(
            provider=Provider(), verifier=Verifier(),
            instant_commands=False)
        seen = []
        def fake_fresh(buffer, current, *, settle_s=0.35):
            seen.append(settle_s)
            return current
        s._fresh_verification_frame = fake_fresh
        result = s.run_instruction("search the web")
        self.assertTrue(result.verified)
        self.assertIn(_completion_settle_seconds(actions), seen)


class TestAdaptiveVerificationSettle(unittest.TestCase):
    class _TimedBuffer:
        """Scripted frame buffer advancing frames on a wall-clock schedule."""

        def __init__(self, current, schedule=()):
            self.current = current
            self._schedule = list(schedule)
            self._t0 = time.monotonic()
            self.get_newer_calls = 0

        def _advance(self):
            elapsed = time.monotonic() - self._t0
            while self._schedule and self._schedule[0][0] <= elapsed:
                self.current = self._schedule.pop(0)[1]
            return self.current

        def get_newer_than(self, seq, timeout=0.5):
            self.get_newer_calls += 1
            deadline = time.monotonic() + timeout
            while True:
                frame = self._advance()
                if frame.seq > seq:
                    return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(0.01, remaining))

        def get_latest(self, timeout=1.0):
            self._advance()
            return self.current

    @staticmethod
    def _frame(seq, value=0):
        w, h = 8, 8
        return Frame(seq=seq, timestamp=time.monotonic(), width=w, height=h,
                     source="test", pixels=bytes([value]) * (w * h * 3))

    def test_fast_changed_frame_returns_before_navigation_settle(self):
        s, _ = make_session()
        current = self._frame(1, 0)
        changed = self._frame(2, 220)
        buf = self._TimedBuffer(current, [(0.05, changed)])
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current, settle_s=0.6)
        elapsed = time.monotonic() - t0
        self.assertEqual(out.seq, 2)
        # 0.05s change + 0.10s quiescence is far below the 0.6s settle.
        self.assertGreaterEqual(elapsed, 0.08)
        self.assertLess(elapsed, 0.45)

    def test_navigation_returns_newest_frame_after_quiescence(self):
        s, _ = make_session()
        current = self._frame(1, 0)
        first = self._frame(2, 200)
        second = self._frame(3, 240)
        buf = self._TimedBuffer(current, [(0.03, first), (0.10, second)])
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current, settle_s=1.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(out.seq, 3)
        self.assertIsNot(out, current)
        # Navigation quiescence returns well before the full 1.0s settle.
        self.assertLess(elapsed, 0.8)

    def test_unchanged_buffer_waits_and_falls_back_safely(self):
        s, _ = make_session()
        current = self._frame(1, 0)
        buf = self._TimedBuffer(current)
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current, settle_s=0.1)
        elapsed = time.monotonic() - t0
        self.assertIs(out, current)
        self.assertGreaterEqual(elapsed, 0.08)
        # Polled the feed during settle and ran the newer-frame fallback.
        self.assertGreater(buf.get_newer_calls, 1)

    def test_stop_breaks_navigation_settle_early(self):
        import threading as _threading

        s, _ = make_session()
        current = self._frame(1, 0)
        buf = self._TimedBuffer(current)
        _threading.Timer(0.1, s.stop).start()
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current, settle_s=3.5)
        elapsed = time.monotonic() - t0
        self.assertIs(out, current)
        self.assertLess(elapsed, 0.6)

    def test_steer_breaks_navigation_settle_early(self):
        import threading as _threading

        s, _ = make_session()
        current = self._frame(1, 0)
        buf = self._TimedBuffer(current)
        _threading.Timer(0.1, s.queue_steer, args=("change plans",)).start()
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current, settle_s=3.5)
        elapsed = time.monotonic() - t0
        self.assertIs(out, current)
        self.assertLess(elapsed, 0.6)

    def test_default_small_settle_still_obtains_newer_frame(self):
        s, _ = make_session()
        current = self._frame(1, 0)
        # Non-significant (pixel-identical) newer frame: no early return;
        # preserve the short settle and return the fresh frame.
        newer = self._frame(2, 0)
        buf = self._TimedBuffer(current, [(0.02, newer)])
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current)
        elapsed = time.monotonic() - t0
        self.assertEqual(out.seq, 2)
        self.assertGreaterEqual(elapsed, 0.3)

    def test_small_settle_early_returns_after_changed_frame_quiescence(self):
        s, _ = make_session()
        current = self._frame(1, 0)
        changed = self._frame(2, 220)
        buf = self._TimedBuffer(current, [(0.02, changed)])
        t0 = time.monotonic()
        out = s._fresh_verification_frame(buf, current)
        elapsed = time.monotonic() - t0
        self.assertEqual(out.seq, 2)
        self.assertGreaterEqual(elapsed, 0.08)
        self.assertLess(elapsed, 0.28)


class TestSession(unittest.TestCase):
    def test_sync_provider_pointer_forwards_real_cursor_norm(self):
        # Dexter's obs state previously always saw (0.5, 0.5); the
        # session must forward the real pointer normalized to the frame.
        from openskydive.frames import Frame

        seen = []

        class PointerProvider:
            name = "ptr"

            def set_pointer_norm(self, nx, ny):
                seen.append((round(nx, 3), round(ny, 3)))

            def plan(self, instruction, frame, history):
                return []

        s, backend = make_session(provider=PointerProvider())
        backend.simulate_user_move(160, 50)  # 320x200 frame -> (0.5, 0.25)
        s._sync_provider_pointer(Frame(seq=1, timestamp=0.0, width=320,
                                       height=200, source="synthetic"))
        self.assertEqual(seen, [(0.5, 0.25)])

    def test_run_instruction_marks_app_activity_begin_end(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        events = []
        s, _backend = make_session()
        with patch.object(sl, "begin_activity",
                          lambda: events.append("begin")), \
                patch.object(sl, "end_activity",
                             lambda: events.append("end")):
            s.run_instruction("click at 42,77")
        self.assertEqual(events, ["begin", "end"])

    def test_end_to_end_text_instruction(self):
        s, backend = make_session()
        r = s.run_instruction("open editor, circle the save button and type hello")
        kinds = [a.kind for a in backend.executed]
        self.assertIn("open_app", kinds)
        self.assertIn("type", kinds)
        self.assertTrue(any(e["kind"] == "annotate" for e in s.overlay.events))
        self.assertGreater(r.frames_produced, 0)
        self.assertIsNone(r.stopped_by)

    def test_session_dispatches_frame_stream_to_plan_stream_provider(self):
        # F1 model-facing half: a provider exposing plan_stream must
        # receive the recent perceived frames (oldest→newest), growing
        # as the stream advances — not single-PNG plan() calls.
        stream_calls = []

        class StreamProvider:
            name = "stream"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                raise AssertionError("plan() must not be used when plan_stream exists")

            def plan_stream(self, instruction, frames, history):
                stream_calls.append([f.seq for f in frames])
                self.calls += 1
                if self.calls <= 2:
                    return [Action("click", {"x": 10, "y": 10}, "stream")]
                return []

        s, _ = make_session(provider=StreamProvider())
        r = s.run_instruction("click twice")
        self.assertEqual(len(r.executed), 2)
        self.assertGreaterEqual(len(stream_calls), 3)
        for seqs in stream_calls:
            self.assertEqual(seqs, sorted(seqs))  # chronological
        # Later calls carry at least as much stream context as earlier ones.
        self.assertGreaterEqual(len(stream_calls[-1]), len(stream_calls[0]))
        # Newest frame in the last call is newer than in the first.
        self.assertGreater(stream_calls[-1][-1], stream_calls[0][-1])

    def test_usage_limit_stops_instruction_and_accumulates(self):
        # Usage metering (F13 local analogue): session time spent
        # running instructions accumulates across calls; once the
        # configured limit is reached mid-run the instruction stops
        # with reason 'usage-limit' instead of acting further.
        s, _ = make_session(usage_limit_s=0.05)
        r = s.run_instruction("open editor, circle the save button and type hello")
        self.assertEqual(r.stopped_by, "usage-limit")
        self.assertLess(len(r.executed), 3)  # stopped before finishing all steps
        report = s.usage_report()
        self.assertGreaterEqual(report["used_s"], 0.05)
        self.assertEqual(report["limit_s"], 0.05)
        self.assertTrue(report["exhausted"])
        # A later instruction also refuses to act (budget already spent).
        r2 = s.run_instruction("click at 1,1")
        self.assertEqual(r2.stopped_by, "usage-limit")
        self.assertEqual(r2.executed, [])

    def test_no_usage_limit_by_default(self):
        s, _ = make_session()
        r = s.run_instruction("click at 42,77")
        self.assertIsNone(r.stopped_by)
        self.assertFalse(s.usage_report()["exhausted"])
        self.assertIsNone(s.usage_report()["limit_s"])

    def test_mid_task_steering_changes_instruction_between_steps(self):
        # Steering (F3): a steer queued while a task is running takes
        # effect between steps — the next plan call receives the new
        # instruction, the old one is abandoned mid-task.
        seen_instructions = []

        class SteeringProvider:
            name = "steering"

            def __init__(self):
                self.calls = 0
                self.session = None

            def plan(self, instruction, frame, history):
                seen_instructions.append(instruction)
                self.calls += 1
                if self.calls == 1:
                    self.session.queue_steer("type hello")
                    return [Action("click", {"x": 10, "y": 10}, "steering")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "steering")]
                return []

        provider = SteeringProvider()
        s, _ = make_session(provider=provider, instant_commands=False)
        provider.session = s
        r = s.run_instruction("click at 10,10")
        self.assertEqual(r.steered, ["type hello"])
        self.assertIn("steer", [e.kind for e in r.events])
        kinds = [a.split()[0] for a in r.executed]
        self.assertEqual(kinds, ["click", "type"])
        self.assertEqual(seen_instructions[0], "click at 10,10")
        self.assertIn("type hello", seen_instructions[1:])

    def test_conversation_history_carries_across_instructions(self):
        # Conversational memory: later plan calls receive prior user
        # turns and agent summaries, not only action descriptions.
        recorded = []

        class RecordingProvider:
            name = "recording"

            def plan(self, instruction, frame, history):
                recorded.append((instruction, list(history)))
                return []

        s, _ = make_session(provider=RecordingProvider(), instant_commands=False)
        s.run_instruction("click at 42,77")
        recorded.clear()
        s.run_instruction("type goodbye")
        flat = [h for _, hist in recorded for h in hist]
        self.assertTrue(any("user: click at 42,77" in h for h in flat),
                        f"prior user turn missing from history: {flat}")
        self.assertTrue(any(h.startswith("agent:") for h in flat),
                        f"agent summary missing from history: {flat}")

    def test_steer_preempts_executor_pacing_delay(self):
        # During-action steering (1/3): a steer queued before execute
        # preempts the long pacing sleep (open_app at cursor_speed 0.1
        # would otherwise sleep 2.5 s) — the action still happened,
        # the steer applies immediately after.
        import time as _time

        class PacingProvider:
            name = "pacing"

            def __init__(self):
                self.calls = 0
                self.session = None

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    self.session.queue_steer("type hello")
                    return [Action("open_app", {"app": "editor"}, "pacing")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "pacing")]
                return []

        provider = PacingProvider()
        s, _ = make_session(provider=provider, cursor_speed=0.1,
                            instant_commands=False)
        provider.session = s
        t0 = _time.monotonic()
        r = s.run_instruction("open editor")
        elapsed = _time.monotonic() - t0
        self.assertLess(elapsed, 1.5,
                        f"pacing preempt failed: took {elapsed:.2f}s")
        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual([a.split()[0] for a in r.executed],
                         ["open_app", "type"])

    def test_post_action_frame_request_shortens_wait_below_fps_interval(self):
        # A 1 fps stream would make the next 1/fps tick take a full second;
        # after an action the session gives a short settle then requests an
        # early capture, so the next plan sees a newer frame promptly.
        import time as _time

        class OnceProvider:
            name = "once"

            def __init__(self):
                self.seen = []
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.seen.append(frame.seq)
                self.calls += 1
                if self.calls == 1:
                    return [Action("click", {"x": 10, "y": 10}, "once")]
                return []

        provider = OnceProvider()
        s, _ = make_session(provider=provider, fps=1.0,
                            frame_wait_timeout=0.5,
                            post_action_settle_s=0.02,
                            instant_commands=False)
        t0 = _time.monotonic()
        r = s.run_instruction("click the thing")
        elapsed = _time.monotonic() - t0
        self.assertEqual(len(r.executed), 1)
        self.assertGreaterEqual(len(provider.seen), 2)
        self.assertGreater(provider.seen[1], provider.seen[0])
        self.assertLess(elapsed, 0.4,
                        f"frame request did not beat 1 fps interval: {elapsed:.2f}s")

    def test_plan_stream_collapses_identical_static_frames(self):
        # Change-gated model stream: a static screen must not send N copies
        # of the same PNG; the newest frame replaces the identical tail.
        import time as _time
        from openskydive.frames import Frame

        class StaticSource:
            name = "static"

            def __init__(self):
                inner = SyntheticFrameSource(32, 20)
                self._pixels = inner.grab(0).pixels

            def grab(self, seq):
                return Frame(seq=seq, timestamp=_time.monotonic(),
                             width=32, height=20, source=self.name,
                             pixels=self._pixels)

        class StreamProvider:
            name = "stream"

            def __init__(self):
                self.calls = []

            def plan_stream(self, instruction, frames, history):
                self.calls.append([f.seq for f in frames])
                if len(self.calls) < 3:
                    return [Action("click", {"x": 5, "y": 5}, "stream")]
                return []

        provider = StreamProvider()
        session = AgentSession(
            StaticSource(), SyntheticInputBackend(), provider,
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 post_action_settle_s=0.0,
                                 instant_commands=False))
        r = session.run_instruction("click it twice")
        self.assertEqual(len(r.executed), 2)
        self.assertEqual([len(c) for c in provider.calls], [1, 1, 1])
        newest = [c[-1] for c in provider.calls]
        self.assertTrue(all(b > a for a, b in zip(newest, newest[1:])),
                        f"stream must keep newest seq: {newest}")

    def test_steer_preempts_frame_wait(self):
        # During-action steering (2/3): a steer arriving from another
        # thread while waiting for the next frame (long timeout,
        # source stops producing newer frames) breaks the wait and
        # applies at the top of the loop instead of timing out.
        import threading as _threading
        import time as _time

        class OneFrameSource:
            name = "one-frame"

            def __init__(self):
                self._inner = SyntheticFrameSource(320, 200)

            def grab(self, seq):
                if seq == 0:
                    return self._inner.grab(0)
                _time.sleep(0.4)
                raise RuntimeError("source exhausted")

        class WaitingProvider:
            name = "waiting"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    return [Action("click", {"x": 10, "y": 10}, "waiting")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "waiting")]
                return []

        s, _backend = make_session(provider=WaitingProvider(),
                                   cursor_speed=10.0, frame_wait_timeout=2.0)
        s.frame_source = OneFrameSource()
        _threading.Timer(0.3, s.queue_steer, args=("type hello",)).start()
        t0 = _time.monotonic()
        r = s.run_instruction("click at 10,10")
        elapsed = _time.monotonic() - t0
        # The property under test: the steer is applied ~0.3 s in,
        # not after the 2 s frame-wait timeout. (Total elapsed also
        # includes the final re-perception wait after the last
        # action, since this stub source never produces seq>0.)
        start_ts = r.events[0].ts
        steer_ev = next(e for e in r.events if e.kind == "steer")
        self.assertLess(steer_ev.ts - start_ts, 1.5,
                        f"frame-wait preempt failed: steer at "
                        f"{steer_ev.ts - start_ts:.2f}s, total {elapsed:.2f}s")
        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual([a.split()[0] for a in r.executed],
                         ["click", "type"])

    def test_steer_abandons_inflight_plan_thread(self):
        # During-action steering (3/3): with a provider timeout
        # configured (plan runs on a thread), a steer arriving while
        # the plan is in flight abandons that plan — its click is
        # never executed — and the steered instruction plans instead.
        import threading as _threading
        import time as _time

        class SlowProvider:
            name = "slow"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    _time.sleep(3.0)
                    return [Action("click", {"x": 10, "y": 10}, "slow")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "slow")]
                return []

        s, _ = make_session(provider=SlowProvider(), provider_timeout_s=10.0)
        _threading.Timer(0.3, s.queue_steer, args=("type hello",)).start()
        t0 = _time.monotonic()
        r = s.run_instruction("click at 10,10")
        elapsed = _time.monotonic() - t0
        self.assertLess(elapsed, 2.0,
                        f"plan abandon failed: took {elapsed:.2f}s")
        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual([a.split()[0] for a in r.executed], ["type"])

    def test_steer_abandons_slow_plan_without_provider_timeout(self):
        # During-action steering (4/4): even with NO provider timeout
        # configured, plan calls run on the chunked-join thread path
        # when steering is enabled (default), so a steer arriving
        # mid-plan abandons the slow synchronous plan — its click is
        # never executed and the steered instruction plans instead.
        import threading as _threading
        import time as _time

        class SlowSyncProvider:
            name = "slow-sync"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    _time.sleep(3.0)
                    return [Action("click", {"x": 10, "y": 10}, "slow-sync")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "slow-sync")]
                return []

        s, _ = make_session(provider=SlowSyncProvider())  # no timeout set
        self.assertIsNone(s.config.provider_timeout_s)
        self.assertTrue(s.config.interruptible_plans)
        _threading.Timer(0.3, s.queue_steer, args=("type hello",)).start()
        t0 = _time.monotonic()
        r = s.run_instruction("click at 10,10")
        elapsed = _time.monotonic() - t0
        self.assertLess(elapsed, 2.0,
                        f"sync-plan abandon failed: took {elapsed:.2f}s")
        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual([a.split()[0] for a in r.executed], ["type"])

    def test_no_interruptible_plans_runs_plan_synchronously(self):
        # Opt-out: interruptible_plans=False keeps the legacy direct
        # call — the slow plan completes and its click executes; the
        # steer only applies at the next step boundary.
        import threading as _threading
        import time as _time

        class SlowProvider:
            name = "slow-legacy"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    _time.sleep(1.2)
                    return [Action("click", {"x": 10, "y": 10}, "slow-legacy")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "slow-legacy")]
                return []

        s, _ = make_session(provider=SlowProvider(),
                            interruptible_plans=False)
        _threading.Timer(0.3, s.queue_steer, args=("type hello",)).start()
        t0 = _time.monotonic()
        r = s.run_instruction("click at 10,10")
        elapsed = _time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 1.2)  # plan ran to completion
        self.assertEqual([a.split()[0] for a in r.executed],
                         ["click", "type"])
        self.assertEqual(r.steered, ["type hello"])

    def test_repeat_limit_stops_looping_provider(self):
        # Termination backstop (live deepseek looped identical clicks
        # until the deadline): after max_identical_repeats identical
        # consecutive executions, stop with reason repeat-limit.
        class AlwaysClick:
            name = "always-click"

            def plan(self, instruction, frame, history):
                return [Action("click", {"x": 42, "y": 77}, "always-click")]

        s, _ = make_session(provider=AlwaysClick(), max_identical_repeats=3)
        r = s.run_instruction("click at 42,77")
        self.assertEqual(r.stopped_by, "repeat-limit")
        self.assertEqual(len(r.executed), 3)
        self.assertIn("repeat-limit", [e.kind for e in r.events])

    def test_repeat_limit_counts_jittered_clicks_within_tolerance(self):
        # Live Gmail failure: Dexter returned 1222,181 / 1222,182 / 1222,183
        # for the same dead click; 1px jitter must not evade the repeat cap.
        class JitterClick:
            name = "jitter-click"

            def __init__(self):
                self.i = 0

            def plan(self, instruction, frame, history):
                self.i += 1
                return [Action("click", {"x": 1222, "y": 180 + self.i},
                               "jitter-click")]

        s, _ = make_session(provider=JitterClick(), max_identical_repeats=3)
        r = s.run_instruction("click compose")
        self.assertEqual(r.stopped_by, "repeat-limit")
        self.assertEqual(len(r.executed), 3)

    def test_two_identical_clicks_do_not_trip_repeat_limit(self):
        # Legitimate repetition under the cap completes normally.
        class ClickTwice:
            name = "click-twice"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls <= 2:
                    return [Action("click", {"x": 42, "y": 77}, "click-twice")]
                return []

        s, _ = make_session(provider=ClickTwice(), max_identical_repeats=3)
        r = s.run_instruction("click twice")
        self.assertIsNone(r.stopped_by)
        self.assertEqual(len(r.executed), 2)

    def test_out_of_bounds_coords_are_clamped_to_frame(self):
        # Live deepseek emitted x=3400 on a 1920 screen: clamp action
        # coordinates into the perceived frame bounds before executing.
        class WildProvider:
            name = "wild"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    return [Action("click", {"x": 3400, "y": 9999}, "wild")]
                return []

        s, backend = make_session(provider=WildProvider())
        r = s.run_instruction("click way off screen")
        clicks = [a for a in backend.executed if a.kind == "click"]
        self.assertEqual(len(clicks), 1)
        self.assertLessEqual(clicks[0].args["x"], 319)
        self.assertLessEqual(clicks[0].args["y"], 199)

    def test_backend_failure_does_not_kill_instruction(self):
        # open_app raising BackendUnavailable (gtk-launch unknown id)
        # must become an action-failed event + blocked record, and the
        # loop continues with the next planned action.
        from openskydive.frames import BackendUnavailable

        def plan_actions():
            return [Action("open_app", {"app": "nope"}, "p"),
                    Action("type", {"text": "hi\n"}, "p")]

        class SeqProvider:
            name = "seq"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                acts = plan_actions()
                return acts[self.calls - 1:self.calls] if self.calls <= 2 else []

        class ExplodingBackend:
            name = "exploding"
            user_moved = False

            def __init__(self):
                self.executed = []

            def open_app(self, app):
                raise BackendUnavailable("gtk-launch: no such application")

            def type_text(self, text):
                self.executed.append(Action("type", {"text": text}, "exploding"))

            def get_pointer(self):
                return (0, 0)

            def move(self, x, y):
                pass

            def click(self, x, y):
                pass

            def double_click(self, x, y):
                pass

            def right_click(self, x, y):
                pass

            def drag(self, x1, y1, x2, y2):
                pass

            def scroll(self, direction, amount=3, x=None, y=None):
                pass

            def press_key(self, keys):
                pass

        from openskydive.session import AgentSession, SessionConfig
        from openskydive.frames import SyntheticFrameSource
        from openskydive.overlay import HeadlessOverlay
        session = AgentSession(
            SyntheticFrameSource(320, 200), ExplodingBackend(), SeqProvider(),
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05))
        r = session.run_instruction("open nope and type hi")
        self.assertIn("action-failed", [e.kind for e in r.events])
        self.assertEqual(len(r.blocked), 1)
        self.assertEqual([a.kind for a in session.input_backend.executed],
                         ["type"])

    def test_chunk_provider_executes_full_gesture_chunk_per_plan(self):
        # Dexter-style chunking: a provider with execute_chunk=True
        # returns a gesture chunk per plan; the session executes the
        # whole chunk (guard-checked per action) before re-planning,
        # instead of truncating to actions[0] and replanning.
        class ChunkProvider:
            name = "dexter"
            execute_chunk = True

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    return [Action("move", {"x": 10, "y": 10}, "dexter"),
                            Action("click", {"x": 10, "y": 10}, "dexter"),
                            Action("click", {"x": 20, "y": 20}, "dexter")]
                return []

        s, backend = make_session(provider=ChunkProvider())
        r = s.run_instruction("Click the center of the screen")
        self.assertEqual([a.kind for a in backend.executed],
                         ["move", "click", "click"])
        # One perception cycle for the whole chunk + done check.
        perceived = [e for e in r.events if e.kind == "perceived"]
        self.assertEqual(len(perceived), 2)

    def test_chunk_is_dropped_when_steer_arrives(self):
        # A steer queued during chunk execution abandons the rest of
        # the chunk (queued gesture actions must not fire stale).
        class ChunkProvider:
            name = "dexter"
            execute_chunk = True

            def __init__(self):
                self.calls = 0
                self.session = None

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    self.session.queue_steer("type hello")
                    return [Action("click", {"x": 1, "y": 1}, "dexter"),
                            Action("click", {"x": 2, "y": 2}, "dexter"),
                            Action("click", {"x": 3, "y": 3}, "dexter")]
                if instruction == "type hello" and self.calls == 2:
                    return [Action("type", {"text": "hello\n"}, "chunk")]
                return []

        provider = ChunkProvider()
        s, backend = make_session(provider=provider)
        provider.session = s
        r = s.run_instruction("click stuff")
        self.assertEqual(r.steered, ["type hello"])
        self.assertEqual([a.kind for a in backend.executed],
                         ["click", "type"])  # rest of chunk dropped

    def test_streaming_reperception_between_steps(self):
        seen_seqs = []

        class CountingProvider:
            name = "counting"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                seen_seqs.append(frame.seq)
                self.calls += 1
                if self.calls <= 2:
                    return [Action("click", {"x": 10, "y": 10}, "counting")]
                return []

        s, _ = make_session(provider=CountingProvider())
        r = s.run_instruction("click twice")
        self.assertEqual(len(r.executed), 2)
        self.assertEqual(len(seen_seqs), 3)  # re-planned per step, plus done check
        self.assertTrue(all(b > a for a, b in zip(seen_seqs, seen_seqs[1:])),
                        f"frame seqs must advance every step: {seen_seqs}")
        perceived = [e for e in r.events if e.kind == "perceived"]
        self.assertGreaterEqual(len(perceived), 2)

    def test_overlay_style_applied_from_instruction(self):
        s, _ = make_session()
        r = s.run_instruction(
            "make the background red, text color white and the text bigger")
        self.assertTrue(any("overlay_style" in e for e in r.executed))
        self.assertEqual(s.overlay.style,
                         {"bg": "red", "fg": "white", "font_size": 18})

    def test_deadline_stops_instruction(self):
        import time as _time

        class SlowProvider:
            name = "slow"

            def plan(self, instruction, frame, history):
                _time.sleep(0.05)
                return [Action("click", {"x": 10, "y": 10}, "slow")]

        # Repeat-limit disabled: this test isolates the deadline path
        # (identical clicks would otherwise trip repeat-limit first).
        s, _ = make_session(provider=SlowProvider(), max_seconds=0.25,
                            max_identical_repeats=0)
        r = s.run_instruction("click forever")
        self.assertEqual(r.stopped_by, "deadline")
        self.assertGreaterEqual(len(r.executed), 1)
        self.assertLess(len(r.executed), 25)  # stopped well before max_steps

    def test_provider_timeout_aborts_hung_plan(self):
        import time as _time

        class HungProvider:
            name = "hung"

            def plan(self, instruction, frame, history):
                _time.sleep(2)
                return [Action("click", {"x": 1, "y": 1}, "hung")]

        s, _ = make_session(provider=HungProvider(), provider_timeout_s=0.1,
                            instant_commands=False)
        t0 = _time.monotonic()
        r = s.run_instruction("click")
        elapsed = _time.monotonic() - t0
        self.assertEqual(r.stopped_by, "provider-timeout")
        self.assertEqual(r.executed, [])
        self.assertLess(elapsed, 1.5)

    def test_announce_actions_speaks_executed(self):
        spoken = []

        class FakeTTS:
            def speak(self, text):
                spoken.append(text)
                return True

        session = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(),
            MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
            speech_output=FakeTTS(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.1,
                                 announce_actions=True))
        r = session.run_instruction("click at 42,77")
        self.assertTrue(r.executed)
        self.assertTrue(any("click" in s for s in spoken), spoken)
        self.assertTrue(any(e.kind == "speak" for e in r.events))

    def test_announce_off_by_default(self):
        spoken = []

        class FakeTTS:
            def speak(self, text):
                spoken.append(text)
                return True

        session = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(),
            MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
            speech_output=FakeTTS(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.1))
        r = session.run_instruction("click at 42,77")
        self.assertTrue(r.executed)
        self.assertEqual(spoken, [])

    def test_executed_event_records_risk_score(self):
        s, _ = make_session()
        r = s.run_instruction("click at 42,77")
        executed = [e for e in r.events if e.kind == "executed"]
        self.assertTrue(executed)
        self.assertTrue(all(e.text.startswith("risk=") for e in executed))
        self.assertIn("risk=0", [e.text for e in executed])

    def test_first_frame_timeout_config(self):
        import time as _time

        class SlowFrameSource(SyntheticFrameSource):
            def grab(self, seq):
                _time.sleep(3.0)
                return super().grab(seq)

        def run_with(first_timeout):
            session = AgentSession(
                SlowFrameSource(320, 200), SyntheticInputBackend(),
                MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, frame_wait_timeout=0.1,
                                     first_frame_timeout=first_timeout))
            return session.run_instruction("click at 42,77")

        self.assertEqual(run_with(1.0).stopped_by, "no-frame")
        self.assertTrue(run_with(6.0).executed)

    def test_type_event_records_ml_risk(self):
        s, _ = make_session()
        r = s.run_instruction("type hello world")
        texts = [e.text for e in r.events if e.kind == "executed"]
        self.assertTrue(any(" ml=" in t for t in texts), texts)

    def test_realtime_provider_drives_session_loop(self):
        from openskydive.providers import RealtimeAudioProvider

        calls = {"n": 0}

        def transport(events):
            calls["n"] += 1
            if calls["n"] > 1:
                return []  # subsequent plans: done (no more actions)
            return [{"type": "response.output_item.added",
                     "item": {"type": "function_call", "name": "click",
                              "arguments": '{"kind":"click","x":7,"y":8}'}}]

        s, backend = make_session(
            provider=RealtimeAudioProvider(transport=transport))
        r = s.run_instruction("click at 7,8")
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertEqual(backend.executed[0].args, {"x": 7, "y": 8})
        self.assertIsNone(r.stopped_by)

    def test_audio_instruction_executes_provider_action(self):
        from openskydive.providers import RealtimeAudioProvider

        sent = []

        def transport(events):
            sent.extend(events)
            return [{"type": "response.output_item.added",
                     "item": {"type": "function_call", "name": "click",
                              "arguments": '{"kind":"click","x":7,"y":8}'}}]

        s, backend = make_session(
            provider=RealtimeAudioProvider(transport=transport))
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertEqual(backend.executed[0].args, {"x": 7, "y": 8})
        self.assertTrue(any(e["type"] == "input_audio_buffer.append"
                            for e in sent))
        self.assertIsNone(r.stopped_by)

    def test_audio_instruction_sets_listening_level_during_plan(self):
        captured = {}

        class CapturingAudioProvider:
            name = "capture-audio"

            def __init__(self):
                self.session = None

            def plan_from_audio(self, chunks, frame, history):
                captured["during"] = self.session.listening_level
                captured["overlay_levels"] = [
                    e.get("level") for e in self.session.overlay.events
                    if e["kind"] == "listening"]
                return [Action("click", {"x": 7, "y": 8}, "capture-audio")]

        provider = CapturingAudioProvider()
        s, backend = make_session(provider=provider)
        provider.session = s
        self.assertIsNone(s.listening_level)
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual(captured["during"], 0.0)
        self.assertIsNotNone(captured["during"])
        self.assertIn(0.0, captured["overlay_levels"])
        self.assertIsNone(s.listening_level)
        self.assertEqual(
            [e.get("level") for e in s.overlay.events if e["kind"] == "listening"][-1],
            None)
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertIsNone(r.stopped_by)

    def test_steer_abandons_slow_audio_plan(self):
        # F3 audio parity: plan_from_audio runs on the same
        # chunked-join thread path as text plans (interruptible by
        # default), so a steer queued mid-plan abandons it — the
        # slow click action is never executed.
        import threading as _threading
        import time as _time

        class SlowAudioProvider:
            name = "slow-audio"

            def plan_from_audio(self, chunks, frame, history):
                _time.sleep(3.0)
                return [Action("click", {"x": 7, "y": 8}, "slow-audio")]

        s, backend = make_session(provider=SlowAudioProvider())
        self.assertTrue(s.config.interruptible_plans)
        _threading.Timer(0.3, s.queue_steer, args=("stop that",)).start()
        t0 = _time.monotonic()
        r = s.run_audio_instruction([b"\x01\x02"])
        elapsed = _time.monotonic() - t0
        self.assertLess(elapsed, 2.0,
                        f"audio plan abandon failed: took {elapsed:.2f}s")
        self.assertEqual(r.stopped_by, "steered")
        self.assertEqual(backend.executed, [])
        self.assertIn("steered", [e.kind for e in r.events])

    def test_audio_plan_synchronous_when_interruptible_disabled(self):
        # Opt-out preserved for audio too: interruptible_plans=False
        # (and no provider timeout) calls plan_from_audio directly —
        # the slow plan completes and its click executes.
        import threading as _threading
        import time as _time

        class SlowAudioProvider:
            name = "slow-audio-legacy"

            def plan_from_audio(self, chunks, frame, history):
                _time.sleep(1.2)
                return [Action("click", {"x": 7, "y": 8}, "slow-audio-legacy")]

        s, backend = make_session(provider=SlowAudioProvider(),
                                  interruptible_plans=False)
        _threading.Timer(0.3, s.queue_steer, args=("stop that",)).start()
        t0 = _time.monotonic()
        r = s.run_audio_instruction([b"\x01\x02"])
        elapsed = _time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 1.2)
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertIsNone(r.stopped_by)

    def test_audio_chunk_source_drives_session(self):
        import sys
        from openskydive.providers import RealtimeAudioProvider
        from openskydive.voice import StreamingAudioChunkSource

        sent = []

        def transport(events):
            sent.extend(events)
            return [{"type": "response.output_item.added",
                     "item": {"type": "function_call", "name": "click",
                              "arguments": '{"kind":"click","x":7,"y":8}'}}]

        script = ("import sys,time; "
                  "sys.stdout.buffer.write(b'\\x01\\x02'); "
                  "sys.stdout.buffer.flush(); time.sleep(0.05); "
                  "sys.stdout.buffer.write(b'\\x03\\x04'); "
                  "sys.stdout.buffer.flush()")
        source = StreamingAudioChunkSource([sys.executable, "-c", script])
        self.assertTrue(source.start())
        s, backend = make_session(
            provider=RealtimeAudioProvider(transport=transport))
        try:
            r = s.run_audio_instruction(source.chunks())
        finally:
            source.close()
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertTrue(any(e["type"] == "input_audio_buffer.append"
                            for e in sent))
        self.assertIsNone(r.stopped_by)

    def test_voice_mode_recorded(self):
        s, _ = make_session()
        r = s.run_instruction("click at 42,77", input_mode="voice")
        self.assertEqual(r.input_mode, "voice")
        self.assertTrue(r.executed)

    def test_risky_denied_by_default(self):
        s, backend = make_session()
        r = s.run_instruction("send message: hello")
        self.assertEqual(len(r.denied), 1)
        self.assertEqual(backend.executed, [])

    def test_risky_allowed_with_explicit_confirmer(self):
        s, backend = make_session(guard=SafetyGuard(allowing_confirmer))
        r = s.run_instruction("send message: hello")
        self.assertEqual(len(r.executed), 1)

    def test_blocked_action_never_executed(self):
        s, backend = make_session(provider=StubProvider(
            [Action("type", {"text": "rm -rf / "}, "stub")]))
        r = s.run_instruction("anything")
        self.assertEqual(len(r.blocked), 1)
        self.assertEqual(backend.executed, [])

    def test_stop_before_run_executes_nothing(self):
        s, backend = make_session()
        s.stop()
        r = s.run_instruction("click at 1,1")
        self.assertEqual(r.stopped_by, "stop")
        self.assertEqual(backend.executed, [])

    def test_user_takeover_pauses_and_aborts(self):
        s, backend = make_session()
        backend.simulate_user_move(5, 5)
        r = s.run_instruction("click at 10,10")
        self.assertEqual(r.stopped_by, "takeover")
        self.assertEqual(backend.executed, [])
        self.assertTrue(any(e.kind == "takeover" for e in r.events))

    def test_user_takeover_auto_resumes_after_pointer_idle(self):
        s, backend = make_session(
            provider=MockProvider(),
            takeover_pause_timeout=1.0,
            takeover_auto_resume_s=0.15)
        backend.simulate_user_move(5, 5)
        r = s.run_instruction("click at 10,10")
        self.assertIsNone(r.stopped_by)
        self.assertIn("click x=10 y=10", r.executed)
        kinds = [e.kind for e in r.events]
        self.assertIn("takeover", kinds)
        self.assertIn("takeover-resumed", kinds)
        self.assertFalse(backend.user_moved)

    def test_takeover_auto_resume_resets_while_pointer_keeps_moving(self):
        s, backend = make_session(
            provider=MockProvider(),
            takeover_pause_timeout=1.2,
            takeover_auto_resume_s=0.2)
        move_until = time.monotonic() + 0.35
        counter = {"n": 0}

        def moving_pointer():
            counter["n"] += 1
            if time.monotonic() < move_until:
                return (100 + counter["n"] * 4, 100)
            return (900, 900)

        backend.get_pointer = moving_pointer
        backend.simulate_user_move(5, 5)
        started = time.monotonic()
        r = s.run_instruction("click at 10,10")
        elapsed = time.monotonic() - started
        self.assertIsNone(r.stopped_by)
        self.assertIn("takeover-resumed", [e.kind for e in r.events])
        # Idle timer only starts after the last pointer motion (~0.35s).
        self.assertGreaterEqual(elapsed, 0.45)
        self.assertIn("click x=10 y=10", r.executed)

    def test_takeover_auto_resume_zero_disables_and_timeout_aborts(self):
        s, backend = make_session(
            provider=MockProvider(),
            takeover_pause_timeout=0.1,
            takeover_auto_resume_s=0)
        backend.simulate_user_move(5, 5)
        r = s.run_instruction("click at 10,10")
        self.assertEqual(r.stopped_by, "takeover")
        self.assertNotIn("takeover-resumed", [e.kind for e in r.events])

    def test_drag_x2_y2_plan_executes_without_crashing(self):
        s, backend = make_session(provider=StubProvider([
            Action("drag", {"x1": 10, "y1": 20, "x2": 30, "y2": 40},
                   "stub")
        ]))
        r = s.run_instruction("drag from 10,20 to 30,40")
        self.assertIsNone(r.stopped_by)
        self.assertEqual(r.executed, ["drag x=30 x1=10 y=40 y1=20"])
        drags = [a for a in backend.executed if a.kind == "drag"]
        self.assertEqual(len(drags), 1)
        self.assertEqual(drags[0].args.get("x"), 30)
        self.assertEqual(drags[0].args.get("y"), 40)

    def test_no_frames_retained_by_default(self):
        with TemporaryDirectory() as d:
            s, _ = make_session(output_dir=Path(d) / "frames")
            s.run_instruction("click at 1,1")
            self.assertFalse((Path(d) / "frames").exists())

    def test_retain_frames_only_when_opted_in(self):
        with TemporaryDirectory() as d:
            out = Path(d) / "frames"
            s, _ = make_session(retain_frames=True, output_dir=out)
            s.run_instruction("click at 1,1")
            self.assertTrue(list(out.glob("*.png")))

    def test_esc_esc_detector(self):
        det = EscEscDetector(window=0.8)
        self.assertFalse(det.feed("Escape", now=10.0))
        self.assertTrue(det.feed("Escape", now=10.5))
        self.assertFalse(det.feed("Escape", now=20.0))
        self.assertFalse(det.feed("Escape", now=21.5))  # too slow: not a double-tap
        s, _ = make_session()
        self.assertFalse(s.handle_key("a"))
        s.handle_key("Escape"); self.assertTrue(s.handle_key("Escape"))


class TestPersistentListening(unittest.TestCase):
    def _audio_session(self):
        class AudioProvider:
            name = "persistent-audio"

            def plan_from_audio(self, chunks, frame, history):
                return [Action("click", {"x": 7, "y": 8}, "persistent-audio")]

        s, backend = make_session(provider=AudioProvider())
        return s, backend

    def test_start_stop_listening_sets_level_and_notifies_overlay(self):
        s, _ = make_session()
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)
        s.start_listening()
        self.assertTrue(s.listening_active)
        self.assertEqual(s.listening_level, 0.0)
        self.assertEqual(s.overlay.events[-1],
                         {"kind": "listening", "level": 0.0})
        s.stop_listening()
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)
        self.assertEqual(s.overlay.events[-1],
                         {"kind": "listening", "level": None})

    def test_toggle_listening_flips_persistent_state(self):
        s, _ = make_session()
        s.toggle_listening()
        self.assertTrue(s.listening_active)
        self.assertEqual(s.listening_level, 0.0)
        s.toggle_listening()
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)

    def test_audio_step_restores_level_when_persistent(self):
        s, backend = self._audio_session()
        s.start_listening()
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertIsNone(r.stopped_by)
        # Persistent: the finally restores the idle listening level
        # instead of clearing it — the pill must survive the step.
        self.assertTrue(s.listening_active)
        self.assertEqual(s.listening_level, 0.0)
        levels = [e.get("level") for e in s.overlay.events
                  if e["kind"] == "listening"]
        self.assertEqual(levels[-1], 0.0)
        s.stop_listening()
        self.assertIsNone(s.listening_level)

    def test_audio_step_clears_level_when_not_persistent(self):
        s, backend = self._audio_session()
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)
        self.assertIsNone([e.get("level") for e in s.overlay.events
                           if e["kind"] == "listening"][-1])

    def test_stop_clears_persistent_listening(self):
        s, _ = self._audio_session()
        s.start_listening()
        s.stop()
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)
        self.assertEqual([e.get("level") for e in s.overlay.events
                          if e["kind"] == "listening"][-1], None)

    def test_steered_audio_step_keeps_persistent_listening(self):
        import threading as _threading
        import time as _time

        class SlowAudioProvider:
            name = "slow-persistent-audio"

            def plan_from_audio(self, chunks, frame, history):
                _time.sleep(3.0)
                return [Action("click", {"x": 7, "y": 8}, "slow")]

        s, backend = make_session(provider=SlowAudioProvider())
        s.start_listening()
        _threading.Timer(0.3, s.queue_steer, args=("stop that",)).start()
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual(r.stopped_by, "steered")
        self.assertEqual(backend.executed, [])
        # A steer abandons the plan, not the persistent listening state.
        self.assertTrue(s.listening_active)
        self.assertEqual(s.listening_level, 0.0)


class TestTaskCompletionFixes(unittest.TestCase):
    def test_failed_action_records_failed_context_for_next_plan(self):
        from openskydive.frames import BackendUnavailable

        class FailingBackend(SyntheticInputBackend):
            def open_app(self, app):
                raise BackendUnavailable(f"no such app {app!r}")

        seen_histories = []

        class RecoveringProvider:
            name = "recovering"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                seen_histories.append(list(history))
                if self.calls == 1:
                    return [Action("open_app", {"app": "nope"}, "recovering")]
                if self.calls == 2:
                    return [Action("open_url",
                                   {"url": "https://www.youtube.com"},
                                   "recovering")]
                return []

        backend = FailingBackend()
        provider = RecoveringProvider()
        s = AgentSession(
            SyntheticFrameSource(320, 200), backend, provider,
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 instant_commands=False))
        r = s.run_instruction("open the video site")
        self.assertEqual(r.blocked, ["open_app app='nope'"])
        self.assertEqual(r.executed, ["open_url url='https://www.youtube.com'"])
        self.assertEqual([a.kind for a in backend.executed], ["open_url"])
        failed_line = next(
            h for h in seen_histories[1]
            if h.startswith("FAILED: open_app app='nope'"))
        self.assertIn("no such app 'nope'", failed_line)
        # Failure is persisted as a FAILED marker, not as an executed action.
        self.assertIn(failed_line, s.history)
        self.assertNotIn("open_app app='nope'", s.history)
        self.assertIn("action-failed", [e.kind for e in r.events])
        self.assertIsNone(r.stopped_by)

    def test_identical_moves_do_not_trip_repeat_limit_before_click(self):
        class MovesThenClick:
            name = "moves-then-click"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls <= 4:
                    return [Action("move", {"x": 10, "y": 10}, "m")]
                if self.calls == 5:
                    return [Action("click", {"x": 10, "y": 10}, "m")]
                return []

        s, backend = make_session(provider=MovesThenClick(),
                                  max_identical_repeats=3,
                                  instant_commands=False)
        r = s.run_instruction("move there then click")
        self.assertIsNone(r.stopped_by)
        self.assertEqual([a.kind for a in backend.executed],
                         ["move", "move", "move", "move", "click"])
        self.assertNotIn("repeat-limit", [e.kind for e in r.events])

    def test_repeated_identical_clicks_still_stop_at_repeat_limit(self):
        class AlwaysClick:
            name = "always-click"

            def plan(self, instruction, frame, history):
                return [Action("click", {"x": 42, "y": 77}, "p")]

        s, backend = make_session(provider=AlwaysClick(),
                                  max_identical_repeats=3,
                                  instant_commands=False)
        r = s.run_instruction("click the button")
        self.assertEqual(r.stopped_by, "repeat-limit")
        self.assertEqual(len(backend.executed), 3)

    def test_held_input_released_on_stop_takeover_and_finally(self):
        class TrackedBackend(SyntheticInputBackend):
            def __init__(self):
                super().__init__()
                self.releases = 0

            def release_all(self):
                self.releases += 1
                return super().release_all()

        # Explicit stop releases held input.
        backend = TrackedBackend()
        backend.key_down("ctrl")
        s = AgentSession(
            SyntheticFrameSource(320, 200), backend, MockProvider(),
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05))
        s.stop()
        self.assertGreaterEqual(backend.releases, 1)
        self.assertEqual(backend.held_keys, [])

        # Normal run completion releases in finally.
        class OneClick:
            name = "one-click"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    return [Action("click", {"x": 5, "y": 5}, "p")]
                return []

        backend2 = TrackedBackend()
        s2 = AgentSession(
            SyntheticFrameSource(320, 200), backend2, OneClick(),
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 instant_commands=False))
        s2.run_instruction("click")
        self.assertGreaterEqual(backend2.releases, 1)

        # Takeover pauses/releases immediately.
        backend3 = TrackedBackend()
        backend3.simulate_user_move(3, 4)
        s3 = AgentSession(
            SyntheticFrameSource(320, 200), backend3, MockProvider(),
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 takeover_pause_timeout=0.1,
                                 instant_commands=False))
        r3 = s3.run_instruction("click the button")
        self.assertEqual(r3.stopped_by, "takeover")
        self.assertGreaterEqual(backend3.releases, 1)

        # Backends exposing only let_go() are still cleaned up.
        class LetGoBackend(SyntheticInputBackend):
            release_all = None

            def __init__(self):
                super().__init__()
                self.let_go_calls = 0

            def let_go(self):
                self.let_go_calls += 1
                return []

        backend4 = LetGoBackend()
        s4 = AgentSession(
            SyntheticFrameSource(320, 200), backend4, OneClick(),
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 instant_commands=False))
        s4.run_instruction("click")
        self.assertGreaterEqual(backend4.let_go_calls, 1)


class TestVerificationNoProgressEarlyStop(unittest.TestCase):
    class _StaticFrameSource:
        name = "static-test"

        def __init__(self):
            self.width, self.height = 64, 40
            self.pixels = bytes([10, 20, 30]) * (self.width * self.height)

        def set_pixels(self, pixels):
            self.pixels = pixels

        def grab(self, seq):
            return Frame(seq=seq, timestamp=time.monotonic(),
                         width=self.width, height=self.height,
                         source=self.name, pixels=self.pixels)

    class _ScriptedProvider:
        name = "scripted"

        def __init__(self, batches):
            self.batches = list(batches)
            self.calls = 0
            self.instructions = []

        def plan(self, instruction, frame, history):
            self.calls += 1
            self.instructions.append(instruction)
            idx = self.calls - 1
            if idx >= len(self.batches):
                return []
            batch = self.batches[idx]
            if callable(batch):
                return batch(instruction, frame, history)
            return list(batch)

    class _ScriptedVerifier:
        name = "scripted"

        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = []

        def verify(self, instruction, frame=None, history=None,
                   result_events=None, attempts=1):
            self.calls.append({"attempts": attempts, "frame": frame})
            if not self.outcomes:
                raise AssertionError("verifier called more times than scripted")
            item = self.outcomes.pop(0)
            if callable(item):
                item = item(instruction, attempts)
            return item

    @staticmethod
    def _verdict(verified, reason):
        return VerificationResult(
            verified=verified, reason=reason, confidence=0.8,
            backend="scripted")

    def _session(self, provider, verifier, source, **cfg):
        backend = SyntheticInputBackend()
        cfg.setdefault("fps", 50)
        cfg.setdefault("frame_wait_timeout", 0.05)
        cfg.setdefault("post_action_settle_s", 0.0)
        cfg.setdefault("instant_commands", False)
        cfg.setdefault("verifier", verifier)
        session = AgentSession(
            source, backend, provider,
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(**cfg))
        return session, backend

    def test_no_action_retry_without_progress_stops_after_one_verification(self):
        source = self._StaticFrameSource()
        provider = self._ScriptedProvider([[], [], []])
        verifier = self._ScriptedVerifier([
            self._verdict(False, "still blank"),
            self._verdict(False, "still blank"),
            self._verdict(False, "still blank"),
        ])
        s, backend = self._session(
            provider, verifier, source, max_re_verifications=2)
        r = s.run_instruction("finish the task")

        self.assertEqual(provider.calls, 2)
        self.assertIn("Verifier rejected", provider.instructions[1])
        self.assertEqual(len(verifier.calls), 1)
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        reason = (r.verification_reason or "").lower()
        self.assertIn("no progress", reason)
        self.assertIn("unchanged", reason)
        kinds = [e.kind for e in r.events]
        self.assertIn("unverified", kinds)
        self.assertNotIn("planner-done", kinds)
        unverified = next(e for e in r.events if e.kind == "unverified")
        self.assertIn("unchanged", unverified.text.lower())
        self.assertEqual(backend.executed, [])

    def test_feedback_retry_action_still_allows_verification_recovery(self):
        source = self._StaticFrameSource()
        provider = self._ScriptedProvider([
            [],
            [Action("type", {"text": "title"}, "p")],
            [],
        ])
        verifier = self._ScriptedVerifier([
            self._verdict(False, "blank slide"),
            self._verdict(True, "title visible"),
        ])
        s, backend = self._session(
            provider, verifier, source, max_re_verifications=2)
        r = s.run_instruction("add a title")

        self.assertEqual(provider.calls, 3)
        self.assertEqual([c["attempts"] for c in verifier.calls], [1, 2])
        self.assertEqual([a.kind for a in backend.executed], ["type"])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        kinds = [e.kind for e in r.events]
        self.assertEqual(kinds.count("planner-done"), 1)

    def test_three_attempt_max_still_works_with_action_progress(self):
        source = self._StaticFrameSource()
        provider = self._ScriptedProvider([
            [],
            [Action("click", {"x": 5, "y": 6}, "p")],
            [],
            [Action("click", {"x": 15, "y": 16}, "p")],
            [],
        ])
        verifier = self._ScriptedVerifier([
            self._verdict(False, "not yet"),
            self._verdict(False, "not yet"),
            self._verdict(False, "not yet"),
        ])
        s, backend = self._session(
            provider, verifier, source, max_re_verifications=2)
        r = s.run_instruction("finish the task")

        self.assertEqual(provider.calls, 5)
        self.assertEqual(
            [c["attempts"] for c in verifier.calls], [1, 2, 3])
        self.assertEqual(
            [a.kind for a in backend.executed], ["click", "click"])
        self.assertFalse(r.verified)
        self.assertEqual(r.stopped_by, "unverified")
        kinds = [e.kind for e in r.events]
        self.assertIn("unverified", kinds)
        self.assertNotIn("planner-done", kinds)

    def test_frame_change_only_allows_verification_retry(self):
        source = self._StaticFrameSource()
        changed_pixels = bytes([250, 240, 230]) * (
            source.width * source.height)

        def change_frame_then_claim_done(instruction, frame, history):
            source.set_pixels(changed_pixels)
            time.sleep(0.05)
            return []

        provider = self._ScriptedProvider([
            [],
            change_frame_then_claim_done,
        ])
        verifier = self._ScriptedVerifier([
            self._verdict(False, "old screen"),
            self._verdict(True, "new screen shows result"),
        ])
        s, backend = self._session(
            provider, verifier, source, max_re_verifications=2)
        r = s.run_instruction("show the result")

        self.assertEqual(provider.calls, 2)
        self.assertEqual([c["attempts"] for c in verifier.calls], [1, 2])
        self.assertEqual(backend.executed, [])
        self.assertTrue(r.verified)
        self.assertIsNone(r.stopped_by)
        kinds = [e.kind for e in r.events]
        self.assertEqual(kinds.count("planner-done"), 1)


if __name__ == "__main__":
    unittest.main()
