import contextlib
import json
import os
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


def _pcm(n=3200, value=1000):
    return b"".join(struct.pack("<h", value) for _ in range(n))


def _write_shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@contextlib.contextmanager
def _patched_env(updates: dict, remove: tuple = ()):
    saved = {k: os.environ.get(k) for k in (*updates, *remove)}
    try:
        for key in remove:
            os.environ.pop(key, None)
        os.environ.update(updates)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _FakeWhisperModel:
    def __init__(self, text="from whisper"):
        self.text = text
        self.calls = []

    def transcribe(self, samples, language=None):
        self.calls.append((len(samples), language))

        class Seg:
            def __init__(self, t):
                self.text = t

        return iter([Seg(self.text)]), None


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

        t = VoiceTranscriber(model_factory=lambda: FakeModel(), backend="whisper")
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

        t = VoiceTranscriber(model_factory=factory, backend="whisper")
        self.assertEqual(t.transcribe(b""), "")
        self.assertEqual(t.transcribe(_pcm(800, 0)), "")
        self.assertEqual(calls, [])

    def test_transcribe_model_failure_returns_empty(self):
        from openskydive.gui_voice import VoiceTranscriber

        def factory():
            raise RuntimeError("no model")

        t = VoiceTranscriber(model_factory=factory, backend="whisper")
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

        t = VoiceTranscriber(model_factory=factory, backend="whisper")
        t.transcribe(_pcm(800, 2000))
        t.transcribe(_pcm(800, 2000))
        self.assertEqual(len(loaded), 1)


class TestVoiceTranscriberHex(unittest.TestCase):
    def _fake_env(self, tmp: Path, body: str, extra_hex_model=True):
        bin_dir = tmp / "bin"
        hex_path = bin_dir / "hex"
        _write_shim(hex_path, body)
        models = tmp / "models"
        models.mkdir(exist_ok=True)
        if extra_hex_model:
            (models / "parakeet-unified-en-0.6b-Q8_0.gguf").write_bytes(
                b"gguf")
        updates = {
            "PATH": str(bin_dir),
            "HEX_MODELS_DIR": str(models),
        }
        remove = ("HEX_BIN", "HEX_STT_MODEL", "OPENSKYDIVE_GUI_STT")
        return hex_path, updates, remove

    def test_auto_uses_fake_hex_on_pcm_and_deletes_temp_wav(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            args_file = tmp / "args.json"
            info_file = tmp / "wav.json"
            body = f"""
import json, sys, wave
args = sys.argv[1:]
open({str(args_file)!r}, "w").write(json.dumps(args))
with wave.open(args[-1], "rb") as w:
    info = [w.getnchannels(), w.getsampwidth(), w.getframerate(),
            w.getnframes()]
open({str(info_file)!r}, "w").write(json.dumps(info))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": " open the browser "}}))
"""
            _, updates, remove = self._fake_env(tmp, body)
            with _patched_env(updates, remove):
                t = VoiceTranscriber()
                text = t.transcribe(_pcm(1600, 1000))
            self.assertEqual(text, "open the browser")
            argv = json.loads(args_file.read_text())
            self.assertEqual(argv[:3], ["transcribe", "--json", "--"])
            self.assertEqual(argv[3], t.last_audio_path)
            self.assertTrue(argv[3].endswith(".wav"))
            self.assertIsNotNone(t.last_audio_path)
            self.assertFalse(os.path.exists(t.last_audio_path))
            self.assertEqual(json.loads(info_file.read_text()),
                             [1, 2, 16000, 1600])

    def test_env_whisper_selects_whisper_and_skips_hex(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            marker = tmp / "hex-called"
            body = f"""
import pathlib
pathlib.Path({str(marker)!r}).write_text("called")
print('{{"version": 6, "status": "transcript", "text": "bad"}}')
"""
            _, updates, remove = self._fake_env(tmp, body)
            updates["OPENSKYDIVE_GUI_STT"] = "whisper"
            fake_model = _FakeWhisperModel("from whisper")
            with _patched_env(updates, remove):
                t = VoiceTranscriber(model_factory=lambda: fake_model)
                text = t.transcribe(_pcm(800, 2000))
            self.assertEqual(text, "from whisper")
            self.assertEqual(fake_model.calls, [(800, "en")])
            self.assertFalse(marker.exists())

    def test_invalid_gui_stt_env_warns_and_uses_auto(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body = """
import json
print(json.dumps({"version": 6, "status": "transcript",
                  "text": "hex wins auto"}))
"""
            _, updates, remove = self._fake_env(tmp, body)
            updates["OPENSKYDIVE_GUI_STT"] = "hexx"
            logs = []
            with _patched_env(updates, remove):
                t = VoiceTranscriber(log=logs.append)
                text = t.transcribe(_pcm(800, 2000))
            self.assertEqual(text, "hex wins auto")
            self.assertTrue(any("unknown OPENSKYDIVE_GUI_STT" in line
                                and "hexx" in line and "auto" in line
                                for line in logs), logs)

    def test_auto_falls_back_to_whisper_when_hex_unavailable(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            fake_model = _FakeWhisperModel("no hex here")
            updates = {"PATH": "", "HEX_MODELS_DIR": str(tmp / "models")}
            remove = ("HEX_BIN", "HEX_STT_MODEL", "OPENSKYDIVE_GUI_STT")
            with _patched_env(updates, remove):
                t = VoiceTranscriber(model_factory=lambda: fake_model)
                text = t.transcribe(_pcm(800, 2000))
            self.assertEqual(text, "no hex here")
            self.assertEqual(len(fake_model.calls), 1)
            self.assertIsNone(t.last_audio_path)

    def test_auto_falls_back_when_hex_fails_and_cleans_temp_wav(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            args_file = tmp / "args.json"
            body = f"""
import json, sys
open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{"version": 6, "status": "error",
                    "code": "model-unavailable", "message": "boom"}}))
sys.exit(1)
"""
            _, updates, remove = self._fake_env(tmp, body)
            fake_model = _FakeWhisperModel("fallback text")
            logs = []
            with _patched_env(updates, remove):
                t = VoiceTranscriber(model_factory=lambda: fake_model,
                                     log=logs.append)
                text = t.transcribe(_pcm(800, 2000))
            self.assertEqual(text, "fallback text")
            self.assertEqual(len(fake_model.calls), 1)
            self.assertTrue(args_file.exists())
            self.assertTrue(any("hex stt error" in line for line in logs))
            self.assertIsNotNone(t.last_audio_path)
            self.assertFalse(os.path.exists(t.last_audio_path))

    def test_explicit_hex_failure_does_not_load_whisper(self):
        from openskydive.gui_voice import VoiceTranscriber
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body = """
import json
print(json.dumps({"version": 6, "status": "error",
                  "code": "model-unavailable", "message": "gone"}))
raise SystemExit(1)
"""
            _, updates, remove = self._fake_env(tmp, body)

            def factory():
                raise AssertionError("whisper must not be loaded")

            logs = []
            with _patched_env(updates, remove):
                t = VoiceTranscriber(model_factory=factory, backend="hex",
                                     log=logs.append)
                text = t.transcribe(_pcm(800, 2000))
            self.assertEqual(text, "")
            self.assertTrue(any("hex stt error" in line for line in logs))
            self.assertIsNotNone(t.last_audio_path)
            self.assertFalse(os.path.exists(t.last_audio_path))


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
