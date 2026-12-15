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
        # Real subprocess streaming partials, then final. Each NEW
        # actionable partial must execute one lookahead step BEFORE
        # the stream ends (duplicate partial de-duped); steps continue
        # from history (types, does not re-open).
        script = (
            "import sys,time\n"
            "print('open editor', flush=True); time.sleep(0.05)\n"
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
            partial_results, final_result = _run_voice_stream(
                session, stream, global_esc=False)
        # Duplicate partial de-duped; each new actionable partial ran
        # one lookahead step before the stream ended (open, then type).
        self.assertEqual(len(partial_results), 2)
        self.assertIn("open_app", partial_results[0].executed[0])
        self.assertTrue(any("type" in e for e in partial_results[1].executed),
                        partial_results[1].executed)
        # Final text was already acted on as the last partial.
        self.assertIsNone(final_result)
        self.assertEqual(stream.last_partial, "open editor and type hello")


if __name__ == "__main__":
    unittest.main()
