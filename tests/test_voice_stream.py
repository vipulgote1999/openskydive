import io
import sys
import unittest
from contextlib import redirect_stdout

from openskydive.cli import _run_voice_stream
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.voice import StreamingSpeechInput, is_actionable_partial


class TestActionablePartial(unittest.TestCase):
    def test_verbs_are_actionable(self):
        for text in ("open editor", "click the red button", "type hello",
                     "please delete the file x"):
            self.assertTrue(is_actionable_partial(text), text)

    def test_non_actionable(self):
        for text in ("", "the", "hmm, let me think about", "open", "click"):
            self.assertFalse(is_actionable_partial(text), text)


class TestStreamingEarlyAction(unittest.TestCase):
    def test_partial_acts_before_final_transcript(self):
        # Real subprocess streaming partials, then final. The first
        # actionable partial ("open editor") must execute exactly one
        # step BEFORE the final transcript is consumed; the final run
        # then continues from history (types, does not re-open).
        script = (
            "import sys,time\n"
            "print('open editor', flush=True); time.sleep(0.05)\n"
            "print('open editor and type hello', flush=True)\n"
        )
        session = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(),
            MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.1))
        stream = StreamingSpeechInput([sys.executable, "-c", script])
        out = io.StringIO()
        with redirect_stdout(out):
            partial_result, final_result = _run_voice_stream(
                session, stream, global_esc=False)
        self.assertIsNotNone(partial_result)
        self.assertEqual(len(partial_result.executed), 1)
        self.assertIn("open_app", partial_result.executed[0])
        self.assertIsNotNone(final_result)
        self.assertEqual(final_result.instruction, "open editor and type hello")
        self.assertTrue(any("type" in e for e in final_result.executed),
                        final_result.executed)
        self.assertFalse(any("open_app" in e for e in final_result.executed),
                         "final run must continue from history, not redo step 1")
        self.assertEqual(stream.last_partial, "open editor and type hello")


if __name__ == "__main__":
    unittest.main()
