import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

from openskydive.cli import _addressed_to_agent, _run_voice_stream
from openskydive.decide import Answer, LocalDecider
from openskydive.ollaya import OllayaDecider
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.voice import StreamingSpeechInput


def make_session(decider=None):
    return AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(), MockProvider(),
        guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.1, decider=decider))


class FakeDecider:
    name = "fake"

    def __init__(self, addressed=0.9, intent=0.9, *, drop=None,
                 fail_times=0, error="decider down", container=list,
                 duplicate=None):
        self.addressed = addressed
        self.intent = intent
        self.drop = drop
        self.fail_times = fail_times
        self.error = error
        self.container = container
        self.duplicate = duplicate
        self.calls = []

    async def decide(self, questions, *, text="", images=(), state=None):
        self.calls.append({
            "names": [q.name for q in questions],
            "text": text,
            "state": state,
        })
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError(self.error)
        out = []
        for q in questions:
            if q.name == self.drop:
                continue
            probability = (self.addressed if q.name == "addressed_to_agent"
                           else self.intent)
            out.append(Answer(q.name, q.kind, probability=probability,
                              backend=self.name))
        if self.duplicate:
            original = next(a for a in out if a.name == self.duplicate)
            out.append(Answer(original.name, original.kind,
                              probability=original.probability,
                              backend=self.name))
        return self.container(out)


class ScriptedStream:
    def __init__(self, partials):
        self.partials = list(partials)
        self._index = 0
        self.started = False
        self.closed = False

    def start(self):
        self.started = True
        return True

    def next_partial(self, timeout=30):
        if self._index >= len(self.partials):
            return None
        text = self.partials[self._index]
        self._index += 1
        return text

    @property
    def last_partial(self):
        return self.partials[-1] if self.partials else None

    def close(self):
        self.closed = True


class TestAddressedToAgent(unittest.TestCase):
    def test_no_decider_is_legacy_allow(self):
        s = make_session(None)
        self.assertTrue(_addressed_to_agent(s, "background chatter"))

    def test_local_decider_accepts_commands_and_rejects_chatter(self):
        s = make_session(LocalDecider())
        self.assertTrue(_addressed_to_agent(s, "Open the editor"))
        self.assertTrue(_addressed_to_agent(s, "click the save button"))
        self.assertFalse(_addressed_to_agent(s, "that sounds great thanks"))

    def test_both_predicates_are_requested_together(self):
        d = FakeDecider()
        s = make_session(d)
        self.assertTrue(_addressed_to_agent(s, "Open the editor"))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(d.calls[0]["names"],
                         ["addressed_to_agent", "intent_complete"])
        self.assertEqual(d.calls[0]["text"], "Open the editor")
        self.assertIsNone(d.calls[0]["state"])

    def test_threshold_and_valid_low_blocks(self):
        s = make_session(FakeDecider(addressed=0.49))
        self.assertFalse(_addressed_to_agent(s, "any text"))
        s = make_session(FakeDecider(intent=0.49))
        self.assertFalse(_addressed_to_agent(s, "any text"))
        s = make_session(FakeDecider(addressed=0.5, intent=0.5))
        self.assertTrue(_addressed_to_agent(s, "any text"))

    def test_fail_open_on_invalid_answers_without_caching(self):
        cases = [
            ("addressed_none", {"addressed": None}),
            ("intent_none", {"intent": None}),
            ("addressed_nan", {"addressed": float("nan")}),
            ("intent_nan", {"intent": float("nan")}),
            ("addressed_over", {"addressed": 1.01}),
            ("intent_below", {"intent": -0.01}),
            ("addressed_string", {"addressed": "high"}),
            ("addressed_bool", {"addressed": True}),
            ("missing_addressed", {"drop": "addressed_to_agent"}),
            ("missing_intent", {"drop": "intent_complete"}),
        ]
        for label, kwargs in cases:
            with self.subTest(case=label):
                d = FakeDecider(**kwargs)
                s = make_session(d)
                cache = {}
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertTrue(_addressed_to_agent(s, "open editor", cache))
                self.assertEqual(cache, {})
                self.assertEqual(len(d.calls), 1)
                warning = err.getvalue()
                self.assertIn("decider check failed", warning)
                self.assertIn("allowing voice request", warning)
                # Invalid answers are not cached: a retry calls the decider again.
                with redirect_stderr(io.StringIO()):
                    self.assertTrue(_addressed_to_agent(s, "open editor", cache))
                self.assertEqual(len(d.calls), 2)
                self.assertEqual(cache, {})

    def test_tuple_and_generator_answers_are_accepted(self):
        for label, container in [
            ("tuple", tuple),
            ("generator", lambda items: (a for a in items)),
        ]:
            with self.subTest(container=label):
                d = FakeDecider(container=container)
                s = make_session(d)
                cache = {}
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertTrue(_addressed_to_agent(s, "open editor", cache))
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(cache, {"open editor": True})
                self.assertEqual(len(d.calls), 1)

    def test_duplicate_predicate_answers_fail_open_and_are_not_cached(self):
        for name in ("addressed_to_agent", "intent_complete"):
            with self.subTest(duplicate=name):
                d = FakeDecider(duplicate=name)
                s = make_session(d)
                cache = {}
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertTrue(_addressed_to_agent(s, "open editor", cache))
                self.assertEqual(cache, {})
                warning = err.getvalue()
                self.assertIn("decider check failed", warning)
                self.assertIn(f"duplicate answer for {name!r}", warning)
                self.assertIn("allowing voice request", warning)
                with redirect_stderr(io.StringIO()):
                    self.assertTrue(_addressed_to_agent(s, "open editor", cache))
                self.assertEqual(len(d.calls), 2)
                self.assertEqual(cache, {})

    def test_cache_reuses_verdict_and_changed_text_asks_again(self):
        d = FakeDecider(addressed=0.9, intent=0.9)
        s = make_session(d)
        cache = {}
        self.assertTrue(_addressed_to_agent(s, "Open the editor", cache))
        self.assertTrue(_addressed_to_agent(s, "Open the editor", cache))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(cache, {"Open the editor": True})
        self.assertTrue(_addressed_to_agent(s, "Open the editor now", cache))
        self.assertEqual(len(d.calls), 2)
        self.assertEqual(d.calls[1]["text"], "Open the editor now")
        self.assertEqual(len(cache), 2)

    def test_valid_low_verdict_is_cached_and_skips_decider(self):
        d = FakeDecider(addressed=0.9, intent=0.4)
        s = make_session(d)
        cache = {}
        self.assertFalse(_addressed_to_agent(s, "open editor", cache))
        self.assertFalse(_addressed_to_agent(s, "open editor", cache))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(cache, {"open editor": False})

    def test_exception_fails_open_warns_and_is_not_cached(self):
        d = FakeDecider(
            fail_times=1,
            error="decider down Authorization: Bearer sk-supersecretvalue123")
        s = make_session(d)
        cache = {}
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertTrue(_addressed_to_agent(s, "open editor", cache))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(cache, {})
        warning = err.getvalue()
        self.assertIn("decider check failed", warning)
        self.assertIn("RuntimeError: decider down", warning)
        self.assertNotIn("supersecretvalue", warning)
        self.assertIn("[redacted]", warning)
        # Second attempt retries (failure was not cached) and now succeeds.
        err2 = io.StringIO()
        with redirect_stderr(err2):
            self.assertTrue(_addressed_to_agent(s, "open editor", cache))
        self.assertEqual(len(d.calls), 2)
        self.assertEqual(cache, {"open editor": True})
        self.assertEqual(err2.getvalue(), "")

    def test_incomplete_transcript_fails_closed_on_decider_error(self):
        d = FakeDecider(
            fail_times=1,
            error="decider down Authorization: Bearer sk-supersecretvalue123")
        s = make_session(d)
        cache = {}
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertFalse(_addressed_to_agent(s, "I want you to", cache))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(cache, {})
        warning = err.getvalue()
        self.assertIn("decider check failed", warning)
        self.assertNotIn("supersecretvalue", warning)
        self.assertIn("[redacted]", warning)
        # Error results are not cached: a retry consults the decider again
        # and the valid high score is still trailing-vetoed.
        with redirect_stderr(io.StringIO()):
            self.assertFalse(_addressed_to_agent(s, "I want you to", cache))
        self.assertEqual(len(d.calls), 2)
        self.assertEqual(cache, {"I want you to": False})

    def test_incomplete_transcript_fails_closed_on_malformed_answers(self):
        cases = [
            ("missing_intent", dict(drop="intent_complete")),
            ("out_of_range", dict(addressed=1.1)),
            ("duplicate", dict(duplicate="addressed_to_agent")),
        ]
        for label, kwargs in cases:
            with self.subTest(case=label):
                d = FakeDecider(**kwargs)
                s = make_session(d)
                cache = {}
                with redirect_stderr(io.StringIO()):
                    self.assertFalse(
                        _addressed_to_agent(s, "I want you to", cache))
                self.assertEqual(len(d.calls), 1)
                self.assertEqual(cache, {})

    def test_ollaya_decider_answers_both_predicates(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {
                "answers": {
                    "addressed_to_agent": {"type": "noul", "noul": 0.9},
                    "intent_complete": {"type": "noul", "noul": 0.85},
                }
            }

        decider = OllayaDecider(transport=transport)
        session = make_session(decider)
        self.assertTrue(_addressed_to_agent(session, "Open the editor"))
        payload = captured["payload"]
        self.assertEqual(
            list(payload["questions"]),
            ["addressed_to_agent", "intent_complete"],
        )
        self.assertEqual(
            payload["state"],
            "User says: Open the editor",
        )

        def low_transport(payload):
            return {
                "answers": {
                    "addressed_to_agent": {"type": "noul", "noul": 0.9},
                    "intent_complete": {"type": "noul", "noul": 0.4},
                }
            }

        session = make_session(OllayaDecider(transport=low_transport))
        self.assertFalse(_addressed_to_agent(session, "Open the editor"))

    def test_voice_stream_ignores_unaddressed_final_chatter(self):
        script = "print('that sounds great thanks', flush=True)\n"
        session = make_session(LocalDecider())
        stream = StreamingSpeechInput([sys.executable, "-c", script])
        out = io.StringIO()
        with redirect_stdout(out):
            partials, final = _run_voice_stream(session, stream, global_esc=False)
        self.assertEqual(partials, [])
        self.assertIsNone(final)
        self.assertEqual(session.history, [])

    def test_voice_stream_still_acts_on_addressed_partial(self):
        script = "print('open editor', flush=True)\n"
        session = make_session(LocalDecider())
        stream = StreamingSpeechInput([sys.executable, "-c", script])
        out = io.StringIO()
        with redirect_stdout(out):
            partials, final = _run_voice_stream(session, stream, global_esc=False)
        self.assertEqual(len(partials), 1)
        self.assertIn("open_app", partials[0].executed[0])
        self.assertIsNone(final)

    def test_voice_stream_reuses_decision_for_duplicate_blocked_partial(self):
        d = FakeDecider(addressed=0.9, intent=0.4)
        session = make_session(d)
        stream = ScriptedStream([
            "click the save button",
            "click the save button",
        ])
        out = io.StringIO()
        with redirect_stdout(out):
            partials, final = _run_voice_stream(session, stream, global_esc=False)
        self.assertEqual(partials, [])
        self.assertIsNone(final)
        self.assertEqual(session.history, [])
        # Checked once for the partial; duplicate partial and final transcript
        # reuse the cached verdict.
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(d.calls[0]["text"], "click the save button")
        self.assertTrue(stream.started)
        self.assertTrue(stream.closed)

    def test_voice_stream_asks_again_for_changed_partial(self):
        d = FakeDecider(addressed=0.9, intent=0.4)
        session = make_session(d)
        stream = ScriptedStream([
            "click the save button",
            "click the save button now",
        ])
        out = io.StringIO()
        with redirect_stdout(out):
            partials, final = _run_voice_stream(session, stream, global_esc=False)
        self.assertEqual(partials, [])
        self.assertIsNone(final)
        self.assertEqual(
            [call["text"] for call in d.calls],
            ["click the save button", "click the save button now"])

    def test_voice_stream_cache_is_scoped_per_stream(self):
        d = FakeDecider(addressed=0.9, intent=0.4)
        session = make_session(d)
        for _ in range(2):
            stream = ScriptedStream(["click the save button"])
            out = io.StringIO()
            with redirect_stdout(out):
                partials, final = _run_voice_stream(
                    session, stream, global_esc=False)
            self.assertEqual(partials, [])
            self.assertIsNone(final)
        # Each stream is a fresh utterance, so the decider is called once per
        # stream rather than shared across streams.
        self.assertEqual(len(d.calls), 2)


class TestOllayaCalibrationAndTrailingVeto(unittest.TestCase):
    @staticmethod
    def _transport(addressed, intent):
        def transport(payload):
            return {"answers": {
                "addressed_to_agent": {"type": "noul", "noul": addressed},
                "intent_complete": {"type": "noul", "noul": intent},
            }}
        return transport

    def test_laya_threshold_is_060_generic_stays_050(self):
        session = make_session(OllayaDecider(
            transport=self._transport(0.55, 0.55)))
        self.assertEqual(session.config.decider.addressed_threshold, 0.60)
        self.assertFalse(_addressed_to_agent(session, "Open the editor"))
        session_ok = make_session(OllayaDecider(
            transport=self._transport(0.70, 0.70)))
        self.assertTrue(_addressed_to_agent(session_ok, "Open the editor"))
        generic = make_session(FakeDecider(addressed=0.55, intent=0.55))
        self.assertTrue(_addressed_to_agent(generic, "Open the editor"))

    def test_decima_fallback_threshold_is_030(self):
        decider = OllayaDecider(model="decima:small",
                                transport=self._transport(0.35, 0.35))
        self.assertEqual(decider.addressed_threshold, 0.30)
        session = make_session(decider)
        self.assertTrue(_addressed_to_agent(session, "Open the editor"))
        low = make_session(OllayaDecider(
            model="decima:small", transport=self._transport(0.25, 0.25)))
        self.assertFalse(_addressed_to_agent(low, "Open the editor"))

    def test_threshold_env_override(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ,
                             {"OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD": "0.75"}):
            self.assertEqual(OllayaDecider().addressed_threshold, 0.75)
        with mock.patch.dict(os.environ,
                             {"OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD": "bad"}):
            self.assertEqual(OllayaDecider().addressed_threshold, 0.60)

    def test_trailing_partial_veto_blocks_even_with_high_scores(self):
        session = make_session(FakeDecider(addressed=0.99, intent=0.99))
        for text in ("open the", "click the save button and", "open"):
            with self.subTest(text=text):
                self.assertFalse(_addressed_to_agent(session, text))
        session_o = make_session(OllayaDecider(
            transport=self._transport(0.99, 0.99)))
        self.assertFalse(_addressed_to_agent(session_o, "open the"))
        # A full command still passes.
        self.assertTrue(_addressed_to_agent(session_o, "Open the editor"))

    def test_voice_stream_ignores_high_probability_partial(self):
        d = FakeDecider(addressed=0.99, intent=0.99)
        session = make_session(d)
        stream = ScriptedStream(["click the save button and"])
        out = io.StringIO()
        with redirect_stdout(out):
            partials, final = _run_voice_stream(session, stream, global_esc=False)
        self.assertEqual(partials, [])
        self.assertIsNone(final)
        self.assertEqual(session.history, [])


if __name__ == "__main__":
    unittest.main()
