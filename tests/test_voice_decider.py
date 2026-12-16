import io
import sys
import unittest
from contextlib import redirect_stdout

from openskydive.cli import _addressed_to_agent, _run_voice_stream
from openskydive.decide import Answer, LocalDecider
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


class TestAddressedToAgent(unittest.TestCase):
    def test_no_decider_is_legacy_allow(self):
        s = make_session(None)
        self.assertTrue(_addressed_to_agent(s, "background chatter"))

    def test_local_decider_accepts_commands_and_rejects_chatter(self):
        s = make_session(LocalDecider())
        self.assertTrue(_addressed_to_agent(s, "Open the editor"))
        self.assertTrue(_addressed_to_agent(s, "click the save button"))
        self.assertFalse(_addressed_to_agent(s, "that sounds great thanks"))

    def test_threshold_and_fail_open(self):
        class Fixed:
            name = "fixed"
            def __init__(self, p=None, fail=False):
                self.p, self.fail = p, fail
            async def decide(self, questions, *, text="", images=(), state=None):
                if self.fail:
                    raise RuntimeError("decider down")
                return [Answer(questions[0].name, questions[0].kind,
                               probability=self.p, backend=self.name)]

        s = make_session(Fixed(p=0.49))
        self.assertFalse(_addressed_to_agent(s, "any text"))
        s = make_session(Fixed(p=0.5))
        self.assertTrue(_addressed_to_agent(s, "any text"))
        s = make_session(Fixed(p=None))
        self.assertTrue(_addressed_to_agent(s, "any text"))
        s = make_session(Fixed(fail=True))
        self.assertTrue(_addressed_to_agent(s, "any text"))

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


if __name__ == "__main__":
    unittest.main()
