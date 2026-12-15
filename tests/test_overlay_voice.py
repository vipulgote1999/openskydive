import os
import sys
import unittest

from openskydive.frames import BackendUnavailable
from openskydive.overlay import HeadlessOverlay, resolve_overlay
from openskydive.voice import (
    CommandSpeechInput, MicSpeechInput, NullSpeechInput, NullSpeechOutput,
    resolve_speech_input,
)


class TestOverlay(unittest.TestCase):
    def test_headless_records_events(self):
        ov = HeadlessOverlay()
        ov.show_text("hello")
        ov.annotate(10, 20, 5, "here")
        self.assertEqual([e["kind"] for e in ov.events], ["overlay_text", "annotate"])

    def test_headless_set_style_validates_and_records(self):
        ov = HeadlessOverlay()
        ov.set_style(bg="RED", fg="#00FF00", font_size=99)
        self.assertEqual(ov.style, {"bg": "red", "fg": "#00ff00", "font_size": 48})
        self.assertEqual(ov.events[-1]["kind"], "overlay_style")
        with self.assertRaises(ValueError):
            ov.set_style(bg="not-a-color")

    def test_auto_without_display_is_headless(self):
        saved = os.environ.pop("DISPLAY", None)
        try:
            ov, _ = resolve_overlay("auto")
            self.assertEqual(ov.name, "headless")
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_explicit_tk_without_display_fails_clearly(self):
        saved = os.environ.pop("DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                resolve_overlay("tk")
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


class TestVoice(unittest.TestCase):
    def test_null_backends_degrade_safely(self):
        self.assertIsNone(NullSpeechInput().transcribe())
        self.assertFalse(NullSpeechOutput().speak("hi"))

    def test_command_stt_uses_stdout_transcript(self):
        inp = CommandSpeechInput([sys.executable, "-c", "print('transcribed words')"])
        self.assertEqual(inp.transcribe(), "transcribed words")

    def test_command_stt_failure_is_none_not_crash(self):
        inp = CommandSpeechInput([sys.executable, "-c", "raise SystemExit(3)"])
        self.assertIsNone(inp.transcribe())

    def test_mic_capture_record_transcribe_delete(self):
        # Real subprocesses: fake recorder writes WAV bytes, fake STT
        # reads the {audio} file and prints a transcript. The WAV must
        # be deleted afterwards (never retained).
        recorder = [sys.executable, "-c",
                    "import sys;open(sys.argv[1],'wb').write(b'audio-bytes')", "{out}"]
        stt = [sys.executable, "-c",
               "import sys;print('heard:'+open(sys.argv[1],'rb').read().decode())",
               "{audio}"]
        mic = MicSpeechInput(recorder, stt)
        self.assertEqual(mic.transcribe(), "heard:audio-bytes")
        self.assertIsNotNone(mic.last_audio_path)
        self.assertFalse(os.path.exists(mic.last_audio_path))

    def test_mic_recorder_failure_is_none_not_crash(self):
        mic = MicSpeechInput(
            [sys.executable, "-c", "raise SystemExit(2)", "{out}"],
            [sys.executable, "-c", "print('x')", "{audio}"])
        self.assertIsNone(mic.transcribe())
        self.assertFalse(os.path.exists(mic.last_audio_path))

    def test_resolve_speech_input_from_env(self):
        saved = os.environ.get("OPENSKYDIVE_STT_CMD")
        os.environ["OPENSKYDIVE_STT_CMD"] = f'{sys.executable} -c "print(42)"'
        try:
            inp, _ = resolve_speech_input()
            self.assertEqual(inp.transcribe(), "42")
        finally:
            if saved is None:
                os.environ.pop("OPENSKYDIVE_STT_CMD", None)
            else:
                os.environ["OPENSKYDIVE_STT_CMD"] = saved


if __name__ == "__main__":
    unittest.main()
