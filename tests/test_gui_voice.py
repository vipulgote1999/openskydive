import struct
import threading
import time
import unittest


def _pcm(n=3200, value=1000):
    return b"".join(struct.pack("<h", value) for _ in range(n))


class TestVoiceTranscriber(unittest.TestCase):
    def test_transcribe_decodes_s16_pcm_and_joins_segments(self):
        from openskydive.gui_voice import VoiceTranscriber

        seen = {}

        class FakeSeg:
            def __init__(self, text):
                self.text = text

        class FakeModel:
            def transcribe(self, samples, language=None):
                seen["n"] = len(samples)
                seen["lang"] = language
                seen["float"] = getattr(getattr(samples, "dtype", None),
                                        "name", None)
                return iter([FakeSeg(" open the browser "),
                             FakeSeg("and click save")]), None

        t = VoiceTranscriber(model_factory=lambda: FakeModel())
        text = t.transcribe(_pcm(1600))
        self.assertEqual(text, "open the browser and click save")
        self.assertEqual(seen["n"], 1600)
        self.assertEqual(seen["lang"], "en")
        # numpy available -> float32 ndarray; plain list fallback
        # otherwise (system test python has no numpy).
        try:
            import numpy  # noqa: F401
            self.assertEqual(seen["float"], "float32")
        except ImportError:
            self.assertIsNone(seen["float"])

    def test_transcribe_empty_and_silence_skip_model(self):
        from openskydive.gui_voice import VoiceTranscriber

        calls = []

        def factory():
            calls.append(1)
            raise AssertionError("model must not be loaded for silence")

        t = VoiceTranscriber(model_factory=factory)
        self.assertEqual(t.transcribe(b""), "")
        self.assertEqual(t.transcribe(_pcm(800, 0)), "")
        self.assertEqual(calls, [])

    def test_transcribe_model_failure_returns_empty(self):
        from openskydive.gui_voice import VoiceTranscriber

        def factory():
            raise RuntimeError("no model")

        t = VoiceTranscriber(model_factory=factory)
        self.assertEqual(t.transcribe(_pcm(800, 2000)), "")

    def test_transcribe_caches_model(self):
        from openskydive.gui_voice import VoiceTranscriber

        loaded = []

        class FakeModel:
            def transcribe(self, samples, language=None):
                return iter([]), None

        def factory():
            loaded.append(1)
            return FakeModel()

        t = VoiceTranscriber(model_factory=factory)
        t.transcribe(_pcm(800, 2000))
        t.transcribe(_pcm(800, 2000))
        self.assertEqual(len(loaded), 1)


class FakeSession:
    def __init__(self, active=True):
        self.listening_active = active
        self.listening_level = None
        self.levels = []

    def _set_listening(self, level):
        if not self.listening_active:
            return
        self.listening_level = level
        self.levels.append(level)


class FakeSource:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.started = False
        self.closed = False

    def start(self):
        self.started = True
        return True

    def chunks(self):
        for c in self._chunks:
            if self.closed:
                return
            time.sleep(0.001)
            yield c

    def close(self):
        self.closed = True


class FakeSTT:
    def __init__(self, text="click save"):
        self.text = text
        self.calls = []

    def transcribe(self, pcm):
        self.calls.append(pcm)
        return self.text


class TestGuiVoiceListener(unittest.TestCase):
    def _listener(self, session, stt=None, chunks=None, transcripts=None,
                  segment_s=0.1):
        from openskydive.gui_voice import GuiVoiceListener

        src = FakeSource(chunks if chunks is not None else [_pcm(400)] * 8)
        transcripts = transcripts if transcripts is not None else []
        listener = GuiVoiceListener(
            session, lambda text: transcripts.append(text),
            stt=stt or FakeSTT(), segment_s=segment_s,
            source_factory=lambda: src, busy=lambda: False,
            poll_s=0.01)
        return listener, src, transcripts

    def test_transcribes_segment_and_calls_on_transcript(self):
        s = FakeSession(active=True)
        stt = FakeSTT("open the browser")
        listener, src, transcripts = self._listener(s, stt=stt,
                                                    transcripts=[])
        listener.start()
        try:
            deadline = time.monotonic() + 3.0
            while not transcripts and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertEqual(transcripts, ["open the browser"])
        self.assertTrue(src.started)
        self.assertTrue(src.closed)
        # Level tap observed at least one chunk level.
        self.assertTrue(any(lv > 0 for lv in s.levels))

    def test_no_capture_while_not_listening(self):
        s = FakeSession(active=False)
        stt = FakeSTT()
        listener, src, transcripts = self._listener(s, stt=stt, transcripts=[])
        listener.start()
        time.sleep(0.15)
        listener.stop()
        self.assertEqual(stt.calls, [])
        self.assertEqual(transcripts, [])
        self.assertFalse(src.started)

    def test_toggle_off_stops_capture_mid_stream(self):
        s = FakeSession(active=True)
        stt = FakeSTT()
        chunks = [_pcm(100)] * 100  # 20 KB < 1 s segment (no segment yet)
        listener, src, transcripts = self._listener(
            s, stt=stt, chunks=chunks, transcripts=[], segment_s=1.0)
        listener.start()
        try:
            time.sleep(0.05)
            s.listening_active = False
            deadline = time.monotonic() + 2.0
            while not src.closed and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertTrue(src.closed)
        self.assertEqual(transcripts, [])

    def test_silence_segment_does_not_emit_transcript(self):
        s = FakeSession(active=True)
        stt = FakeSTT("")
        listener, src, transcripts = self._listener(s, stt=stt,
                                                    transcripts=[])
        listener.start()
        try:
            deadline = time.monotonic() + 1.5
            while not stt.calls and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertGreaterEqual(len(stt.calls), 1)
        self.assertEqual(transcripts, [])


class TestControlWindowVoiceSubmit(unittest.TestCase):
    def test_submit_voice_text_fills_entry_and_runs(self):
        from openskydive.gui import ControlWindow

        win = ControlWindow.__new__(ControlWindow)
        win.controller = type("C", (), {"running": False})()
        inserted = []
        win._entry = type("E", (), {
            "delete": lambda self, a, b: None,
            "insert": lambda self, idx, text: inserted.append(text)})()
        ran = []
        win._on_run = lambda: ran.append(1)
        self.assertTrue(win._submit_voice_text("click save"))
        self.assertEqual(inserted, ["click save"])
        self.assertEqual(ran, [1])
        # While running, don't clobber the active instruction.
        win.controller.running = True
        self.assertFalse(win._submit_voice_text("other"))
        self.assertEqual(inserted, ["click save"])


class TestResultSummary(unittest.TestCase):
    def test_summary_reports_executed_count(self):
        from types import SimpleNamespace
        from openskydive.gui import _result_summary

        r = SimpleNamespace(executed=["click"], denied=[], blocked=[],
                            stopped_by=None, events=[])
        self.assertEqual(_result_summary(r), "Done (1 executed)")

    def test_summary_reports_stop_reason_and_provider_error(self):
        from types import SimpleNamespace
        from openskydive.gui import _result_summary

        ev = SimpleNamespace(kind="provider-error", text="401 expired",
                             action="", args=None)
        r = SimpleNamespace(executed=[], denied=[], blocked=[],
                            stopped_by="stop", events=[ev])
        out = _result_summary(r)
        self.assertIn("0 executed", out)
        self.assertIn("stop", out)
        self.assertIn("401 expired", out)

    def test_summary_reports_denied_and_blocked(self):
        from types import SimpleNamespace
        from openskydive.gui import _result_summary

        r = SimpleNamespace(executed=["type"], denied=["send_message x"],
                            blocked=["open_app y"], stopped_by=None,
                            events=[])
        out = _result_summary(r)
        self.assertIn("1 executed", out)
        self.assertIn("1 denied", out)
        self.assertIn("1 blocked", out)


if __name__ == "__main__":
    unittest.main()
