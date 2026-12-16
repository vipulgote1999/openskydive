import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard, allowing_confirmer
from openskydive.session import AgentSession, EscEscDetector, SessionConfig


def make_session(guard=None, provider=None, **cfg):
    backend = SyntheticInputBackend()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider or MockProvider(),
        guard=guard or SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, takeover_pause_timeout=0.15,
                             frame_wait_timeout=0.1, **cfg))
    return session, backend


class StubProvider:
    name = "stub"

    def __init__(self, actions):
        self.actions = actions

    def plan(self, instruction, frame, history):
        # Step contract: return only the first not-yet-seen action.
        remaining = [a for a in self.actions if a.describe() not in history]
        return remaining[:1]


class TestSession(unittest.TestCase):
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
        s, _ = make_session(provider=provider)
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

        s, _ = make_session(provider=RecordingProvider())
        s.run_instruction("click at 42,77")
        recorded.clear()
        s.run_instruction("type goodbye")
        flat = [h for _, hist in recorded for h in hist]
        self.assertTrue(any("user: click at 42,77" in h for h in flat),
                        f"prior user turn missing from history: {flat}")
        self.assertTrue(any(h.startswith("agent:") for h in flat),
                        f"agent summary missing from history: {flat}")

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

        s, _ = make_session(provider=SlowProvider(), max_seconds=0.25)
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

        s, _ = make_session(provider=HungProvider(), provider_timeout_s=0.1)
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


if __name__ == "__main__":
    unittest.main()
