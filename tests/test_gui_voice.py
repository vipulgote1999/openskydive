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


class TestGuiVoiceEndpointing(unittest.TestCase):
    def _make(self, s, stt, chunks, flush_on_release=False, sleep_s=0.0):
        from openskydive.gui_voice import GuiVoiceListener

        class TimedSource(FakeSource):
            def chunks(self):
                for c in self._chunks:
                    if self.closed:
                        return
                    if sleep_s:
                        time.sleep(sleep_s)
                    yield c

        src = TimedSource(chunks)
        transcripts = []
        listener = GuiVoiceListener(
            s, transcripts.append, stt=stt, segment_s=0.05,
            source_factory=lambda: src, busy=lambda: False, poll_s=0.01,
            flush_on_release=flush_on_release)
        return listener, transcripts

    def test_continuous_speech_over_three_seconds_is_one_utterance(self):
        s = FakeSession(active=True)
        stt = FakeSTT("set a reminder for later today")
        # 4 s continuous tone + 600 ms silence (1600-sample = 100 ms chunks)
        chunks = ([_pcm(1600, 2000)] * 40 + [_pcm(1600, 0)] * 6)
        listener, transcripts = self._make(s, stt, chunks)
        listener.start()
        try:
            deadline = time.monotonic() + 3.0
            while not transcripts and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertEqual(transcripts, ["set a reminder for later today"])
        self.assertEqual(len(stt.calls), 1)
        # The one transcription covered the whole >3 s utterance.
        self.assertGreaterEqual(len(stt.calls[0]), 3 * 16000 * 2)

    def test_short_pause_does_not_split_utterance(self):
        s = FakeSession(active=True)
        stt = FakeSTT("open the browser and search")
        # 250 ms speech, 300 ms pause (<500 ms hangover), 250 ms speech,
        # then 600 ms silence.
        chunks = ([_pcm(1600, 3000)] * 3 + [_pcm(1600, 0)] * 3
                  + [_pcm(1600, 3000)] * 3 + [_pcm(1600, 0)] * 6)
        listener, transcripts = self._make(s, stt, chunks)
        listener.start()
        try:
            deadline = time.monotonic() + 3.0
            while not transcripts and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertEqual(transcripts, ["open the browser and search"])
        # Early transcription started in the 300 ms pause, then was
        # discarded when speech resumed; the full utterance was transcribed.
        self.assertEqual(len(stt.calls), 2)

    def test_ptt_release_flushes_spoken_utterance(self):
        s = FakeSession(active=True)
        stt = FakeSTT("open the files app")
        # One 100 ms speech chunk opens the VAD; then PTT is released.
        listener, transcripts = self._make(
            s, stt, [_pcm(1600, 3000)] * 5, flush_on_release=True,
            sleep_s=0.05)
        listener.start()
        try:
            time.sleep(0.08)
            s.listening_active = False
            deadline = time.monotonic() + 2.0
            while not transcripts and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertEqual(transcripts, ["open the files app"])
        self.assertEqual(len(stt.calls), 1)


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


class _GateDecider:
    name = "gate-fake"

    def __init__(self, addressed=0.9, intent=0.9, *, fail_times=0,
                 error="decider down", threshold=None):
        self.addressed = addressed
        self.intent = intent
        self.fail_times = fail_times
        self.error = error
        self.calls = []
        if threshold is not None:
            self.addressed_threshold = threshold

    async def decide(self, questions, *, text="", images=(), state=None):
        from openskydive.decide import Answer
        self.calls.append({"text": text, "state": state,
                           "names": [q.name for q in questions]})
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError(self.error)
        return [
            Answer("addressed_to_agent", "predicate",
                   probability=self.addressed),
            Answer("intent_complete", "predicate",
                   probability=self.intent),
        ]


class _GateSession:
    def __init__(self, decider=None):
        self.listening_active = True
        self.listening_level = None
        self.levels = []
        from types import SimpleNamespace
        self.config = SimpleNamespace(decider=decider, mode="drive")

    def _set_listening(self, level):
        self.listening_level = level
        self.levels.append(level)


class TestGuiVoiceGating(unittest.TestCase):
    def test_gate_blocks_unaddressed_and_incomplete_and_allows_addressed(self):
        from openskydive.gui_voice import gate_voice_transcript

        blocked = _GateSession(_GateDecider(addressed=0.2, intent=0.9))
        logs = []
        self.assertFalse(gate_voice_transcript(
            blocked, "that sounds great", log=logs.append))
        self.assertTrue(any("voice transcript ignored" in x for x in logs))
        low_intent = _GateSession(_GateDecider(addressed=0.9, intent=0.2))
        self.assertFalse(gate_voice_transcript(low_intent, "open the"))
        addressed = _GateSession(_GateDecider(addressed=0.9, intent=0.9))
        self.assertTrue(gate_voice_transcript(
            addressed, "open the editor"))
        self.assertIsNone(addressed.config.decider.calls[0]["state"])

    def test_gate_no_decider_and_cache(self):
        from openskydive.gui_voice import gate_voice_transcript

        no_decider = _GateSession(None)
        self.assertTrue(gate_voice_transcript(no_decider, "open editor"))
        d = _GateDecider(addressed=0.9, intent=0.9)
        session = _GateSession(d)
        cache = {}
        self.assertTrue(gate_voice_transcript(session, "open editor",
                                              cache=cache))
        self.assertTrue(gate_voice_transcript(session, "open editor",
                                              cache=cache))
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(cache, {"open editor": True})

    def test_gate_fail_open_warns_redacted_and_does_not_cache(self):
        from openskydive.gui_voice import gate_voice_transcript

        secret = "sk-supersecretvalue123456"
        d = _GateDecider(fail_times=1,
                         error=f"decider down Bearer {secret}")
        session = _GateSession(d)
        logs = []
        cache = {}
        self.assertTrue(gate_voice_transcript(
            session, "open editor", cache=cache, log=logs.append))
        self.assertEqual(cache, {})
        joined = "\n".join(logs)
        self.assertIn("decider check failed", joined)
        self.assertIn("allowing voice request", joined)
        self.assertNotIn(secret, joined)
        self.assertIn("[redacted]", joined)
        self.assertEqual(len(d.calls), 1)

    def test_listener_drops_blocked_chatter_and_emits_addressed(self):
        from openskydive.gui_voice import GuiVoiceListener

        class SequenceSTT:
            def __init__(self, texts):
                self.texts = list(texts)
                self.calls = 0
            def transcribe(self, pcm):
                self.calls += 1
                return self.texts.pop(0) if self.texts else ""

        s = _GateSession(_GateDecider(addressed=0.9, intent=0.9))
        s.listening_active = True
        # First utterance is background chatter (intent low), second is valid.
        class DeciderSequence(_GateDecider):
            def __init__(self):
                super().__init__()
                self.n = 0
            async def decide(self, questions, **kw):
                from openskydive.decide import Answer
                self.calls.append(kw.get("text"))
                self.n += 1
                low = self.n == 1
                return [
                    Answer("addressed_to_agent", "predicate",
                           probability=0.9),
                    Answer("intent_complete", "predicate",
                           probability=0.1 if low else 0.9),
                ]
        decider = DeciderSequence()
        s.config.decider = decider
        transcripts = []
        # Two spoken utterances separated by >500 ms hangover silence,
        # then trailing silence so VAD closes the second one.
        chunks = ([_pcm(400, 1000)] * 8 + [_pcm(400, 0)] * 22
                  + [_pcm(400, 1000)] * 8 + [_pcm(400, 0)] * 22)
        src = FakeSource(chunks)
        listener = GuiVoiceListener(
            s, transcripts.append,
            stt=SequenceSTT(["that sounds great", "open the browser"]),
            segment_s=0.05, source_factory=lambda: src,
            busy=lambda: False, poll_s=0.01)
        listener.start()
        try:
            deadline = time.monotonic() + 3.0
            while not transcripts and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            listener.stop()
        self.assertEqual(transcripts, ["open the browser"])
        self.assertEqual(decider.calls, ["that sounds great",
                                         "open the browser"])

    def test_transcriber_backend_label_without_loading_model(self):
        from openskydive.gui_voice import VoiceTranscriber

        def factory():
            raise AssertionError("model must not be loaded")

        t = VoiceTranscriber(model_factory=factory, backend="whisper",
                             model="small.en")
        self.assertIn("whisper", t.backend_label().lower())
        self.assertEqual(t._model, None)

    def test_voice_status_labels_and_no_model_load(self):
        from openskydive.gui_voice import VoiceTranscriber, voice_status
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_shim(bin_dir / "hex", "print('{}')\n")
            models = tmp / "models"
            models.mkdir()
            (models / "parakeet-unified-en-0.6b-Q8_0.gguf").write_bytes(
                b"gguf")
            with _patched_env(
                    {"PATH": str(bin_dir), "HEX_MODELS_DIR": str(models)},
                    ("HEX_BIN", "HEX_STT_MODEL", "OPENSKYDIVE_GUI_STT",
                     "OPENSKYDIVE_RECORD_STREAM_CMD")):
                _write_shim(bin_dir / "arecord", "pass\n")
                t = VoiceTranscriber()
                status = voice_status(t)
                self.assertTrue(status["available"])
                self.assertEqual(status["backend"], "hex")
                self.assertIn("Hex", status["label"])
                self.assertIn("arecord", status["label"])
                self.assertIsNone(t._model)
            with _patched_env({"PATH": "", "OPENSKYDIVE_GUI_STT": "auto",
                               "HEX_MODELS_DIR": str(tmp / "missing")},
                              ("HEX_BIN", "HEX_STT_MODEL",
                               "OPENSKYDIVE_RECORD_STREAM_CMD")):
                status = voice_status()
                self.assertFalse(status["available"])
                self.assertEqual(status["backend"], "unavailable")
                self.assertIn("unavailable", status["label"].lower())

    def test_repeated_voice_status_does_not_spam_discovery_logs(self):
        from unittest import mock
        from openskydive import gui_voice, hex_stt, logging_utils as lu
        from openskydive.gui_voice import voice_status

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_shim(bin_dir / "hex", "print('{}')\n")
            _write_shim(bin_dir / "arecord", "pass\n")
            models = tmp / "models"
            models.mkdir()
            (models / "parakeet-unified-en-0.6b-Q8_0.gguf").write_bytes(
                b"gguf")
            log_state = object()
            with _patched_env(
                    {"PATH": str(bin_dir), "HEX_MODELS_DIR": str(models)},
                    ("HEX_BIN", "HEX_STT_MODEL", "OPENSKYDIVE_GUI_STT",
                     "OPENSKYDIVE_RECORD_STREAM_CMD")), \
                    mock.patch.object(lu, "get_logging_state",
                                      return_value=log_state), \
                    mock.patch.object(hex_stt, "_logging_active",
                                      return_value=True), \
                    mock.patch.object(gui_voice, "_logging_active",
                                      return_value=True), \
                    mock.patch.object(hex_stt, "_log_stt_event") as stt_log, \
                    mock.patch.object(gui_voice, "_log_voice") as voice_log:
                for _ in range(20):
                    status = voice_status()
                self.assertTrue(status["available"])
                self.assertEqual(status["backend"], "hex")
                names = [c.args[0] for c in stt_log.call_args_list]
                self.assertEqual(names.count("availability"), 1)
                self.assertEqual(names.count("hex_discovery"), 1)
                self.assertEqual(names.count("model_discovery"), 1)
                voice_names = [c.args[0] for c in voice_log.call_args_list]
                self.assertEqual(voice_names.count("voice_status"), 1)

                with mock.patch.dict(os.environ, {"PATH": ""}):
                    changed = voice_status()
                self.assertFalse(changed["available"])
                self.assertEqual(changed["backend"], "unavailable")
                voice_names = [c.args[0] for c in voice_log.call_args_list]
                self.assertEqual(voice_names.count("voice_status"), 2)


class TestListenShortcutStatus(unittest.TestCase):
    def test_unavailable_reports_reason_without_display(self):
        from openskydive.gui_voice import start_listen_shortcut

        class S:
            listening_active = False

        with _patched_env({}, ("DISPLAY", "WAYLAND_DISPLAY")):
            watcher, status, reason = start_listen_shortcut(S(), mode="toggle")
        self.assertIsNone(watcher)
        self.assertEqual(status, "unavailable")
        self.assertTrue(reason)
        self.assertIn("DISPLAY", reason)

    def test_active_reports_watcher(self):
        from openskydive.gui_voice import start_listen_shortcut
        from unittest import mock

        class FakeWatcher:
            def __init__(self, *a, **k):
                self.listen_machine = None
                self.stopped = False
            def start_watching(self):
                return True
            def stop_watching(self):
                self.stopped = True

        class S:
            listening_active = False
            def start_listening(self):
                pass
            def stop_listening(self):
                pass

        with mock.patch("openskydive.globalkey.GlobalGrabWatcher",
                        FakeWatcher):
            watcher, status, reason = start_listen_shortcut(S(), mode="toggle")
        self.assertIsNotNone(watcher)
        self.assertEqual(status, "active")
        self.assertIsNone(reason)

    def test_unavailable_reports_grab_error(self):
        from openskydive.gui_voice import start_listen_shortcut
        from unittest import mock

        class FailingWatcher:
            def __init__(self, *a, **k):
                self.error = "XGrabKey failed: another client owns the key"
            def start_watching(self):
                return False

        class S:
            listening_active = False
            def start_listening(self):
                pass
            def stop_listening(self):
                pass

        with mock.patch("openskydive.globalkey.GlobalGrabWatcher",
                        FailingWatcher):
            watcher, status, reason = start_listen_shortcut(S(), mode="toggle")
        self.assertIsNone(watcher)
        self.assertEqual(status, "unavailable")
        self.assertIn("XGrabKey failed", reason)

    def test_shortcut_watcher_uses_global_listen_constants_and_callbacks(self):
        from openskydive import globalkey
        from openskydive.gui_voice import start_listen_shortcut
        from unittest import mock

        for mode in ("toggle", "ptt"):
            with self.subTest(mode=mode):
                captured = {}

                class FakeWatcher:
                    def __init__(self, *args, **kwargs):
                        captured["args"] = args
                        captured["kwargs"] = kwargs
                        self.listen_machine = None

                    def start_watching(self):
                        return True

                class S:
                    def __init__(self):
                        self.listening_active = False
                        self.starts = 0
                        self.stops = 0

                    def start_listening(self):
                        self.starts += 1
                        self.listening_active = True

                    def stop_listening(self):
                        self.stops += 1
                        self.listening_active = False

                s = S()
                with mock.patch(
                        "openskydive.globalkey.GlobalGrabWatcher",
                        FakeWatcher):
                    watcher, status, reason = start_listen_shortcut(
                        s, mode=mode)
                self.assertEqual((status, reason), ("active", None))
                kw = captured["kwargs"]
                self.assertEqual(kw["keysym"], globalkey.LISTEN_KEYSYM)
                self.assertEqual(kw["modifiers"], globalkey.LISTEN_MODIFIERS)
                self.assertEqual(kw["grab_mode"], globalkey.GRAB_MODE_SYNC)
                self.assertEqual(kw["state_machine"].mode, mode)
                self.assertIs(watcher.listen_machine, kw["state_machine"])
                kw["on_press"]()
                self.assertTrue(s.listening_active)
                self.assertEqual(s.starts, 1)


class TestGuiVoiceInputMode(unittest.TestCase):
    def test_gui_controller_preserves_voice_input_mode(self):
        from openskydive.gui import GuiController

        class RecordingSession:
            def __init__(self):
                self.ran = []
            def run_instruction(self, text, input_mode="text"):
                self.ran.append((text, input_mode))
                return text
            def stop(self):
                pass
            def set_cursor_speed(self, speed):
                pass

        session = RecordingSession()
        ctl = GuiController(session)
        self.assertTrue(ctl.submit("spoken", input_mode="voice"))
        ctl.pump()
        self.assertEqual(session.ran, [("spoken", "voice")])
        self.assertTrue(ctl.submit("typed"))
        ctl.pump()
        self.assertEqual(session.ran[-1], ("typed", "text"))

    def test_control_window_voice_submit_sets_voice_mode(self):
        from openskydive.gui import ControlWindow

        win = ControlWindow.__new__(ControlWindow)
        submitted = []
        class Controller:
            running = False
            def submit(self, text, input_mode="text"):
                submitted.append((text, input_mode))
                return True
            def start_worker(self):
                return True
        win.controller = Controller()
        win._entry = type("E", (), {
            "delete": lambda self, a, b: None,
            "insert": lambda self, idx, text: None,
            "get": lambda self: "spoken"})()
        win._set_status = lambda *a: None
        win._sync_widget = lambda *a, **k: None
        win._schedule_poll = lambda: None
        win._was_running = False
        self.assertTrue(win._submit_voice_text("spoken"))
        self.assertEqual(submitted[0], ("spoken", "voice"))


if __name__ == "__main__":
    unittest.main()
