import math
import os
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openskydive.voice import (
    audio_utterances, chunk_level, is_stop_utterance, tapped_chunks,
)


def tone(amplitude, n=256):
    samples = [int(amplitude * math.sin(2 * math.pi * i / 16)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class TestChunkLevel(unittest.TestCase):
    def test_silence_is_zero(self):
        self.assertEqual(chunk_level(b"\x00\x00" * 128), 0.0)
        self.assertEqual(chunk_level(b""), 0.0)

    def test_odd_trailing_byte_ignored(self):
        self.assertEqual(chunk_level(b"\x00\x00\xff"), 0.0)
        self.assertEqual(chunk_level(b"\xff"), 0.0)

    def test_loud_tone_above_half(self):
        self.assertGreater(chunk_level(tone(20000)), 0.5)

    def test_quieter_tone_below_louder_tone(self):
        self.assertLess(chunk_level(tone(3000)), chunk_level(tone(20000)))

    def test_level_clamped_to_one(self):
        self.assertLessEqual(chunk_level(tone(32000)), 1.0)
        self.assertEqual(chunk_level(struct.pack("<4h", 32767, 32767, 32767, 32767)), 1.0)


class TestStopUtterance(unittest.TestCase):
    def test_repeated_stop_phrases_are_stop(self):
        for text in (
            "stop",
            "Stop!",
            "stop it",
            "stop now",
            "never mind",
            "Stop! Stop! Stop! Stop!",
            "Stop it! Stop it!",
            "stop " * 12,
            "stop, stop it; never mind!",
            "please stop",
        ):
            self.assertTrue(is_stop_utterance(text), repr(text))

    def test_mixed_tasks_and_negations_are_not_stop(self):
        for text in (
            "",
            "   ",
            "please",
            "stop stop the music",
            "don't stop",
            "do not stop",
            "stop it and open Mail",
            "never mind the music",
            "stopstop",
            None,
        ):
            self.assertFalse(is_stop_utterance(text), repr(text))


class TestTappedChunks(unittest.TestCase):
    def test_yields_unchanged_and_reports_levels(self):
        chunks = [b"\x00\x00" * 64, tone(20000)]
        levels = []
        out = list(tapped_chunks(chunks, levels.append))
        self.assertEqual(out, chunks)
        self.assertEqual(len(levels), 2)
        self.assertEqual(levels[0], 0.0)
        self.assertGreater(levels[1], 0.5)


class TestAudioUtteranceVAD(unittest.TestCase):
    def test_splits_speech_on_hangover_not_fixed_timer(self):
        import struct
        tone = struct.pack("<480h", *([8000] * 480))      # 30 ms voiced
        silence = b"\x00\x00" * 480                      # 30 ms silence
        # 300 ms continuous speech (would be split by fixed 100 ms
        # segments), then 600 ms silence, then another 120 ms utterance.
        chunks = ([tone] * 10 + [silence] * 20 + [tone] * 4
                  + [silence] * 20)
        utterances = list(audio_utterances(chunks, rate=16000))
        self.assertEqual(len(utterances), 2)
        self.assertEqual(len(utterances[0]), 1)
        self.assertGreaterEqual(len(utterances[0][0]), 3000 * 2)
        self.assertGreaterEqual(len(utterances[1][0]), 120 * 16 * 2 - 64)

class TestSpeechOutputResolution(unittest.TestCase):
    def test_resolution_tracks_path_and_logs_only_on_change(self):
        from openskydive import voice

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            espeak = bin_dir / "espeak"
            espeak.write_text(f"#!{sys.executable}\npass\n")
            espeak.chmod(espeak.stat().st_mode | stat.S_IXUSR)
            empty_bin = tmp / "empty"
            empty_bin.mkdir()
            log_state = object()
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}), \
                    mock.patch.object(voice, "_logging_active",
                                      return_value=True), \
                    mock.patch.object(voice._logging_utils,
                                      "get_logging_state",
                                      return_value=log_state), \
                    mock.patch.object(voice, "_log_voice") as log:
                for _ in range(15):
                    out, notice = voice.resolve_speech_output()
                    self.assertEqual(out.argv[0], "espeak")
                    self.assertIn("espeak", notice)
                self.assertEqual(log.call_count, 1)
                self.assertEqual(log.call_args.args[0],
                                 "speech_output_resolution")
                self.assertTrue(log.call_args.args[1]["available"])

                with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
                    out, notice = voice.resolve_speech_output()
                self.assertIsInstance(out, voice.NullSpeechOutput)
                self.assertIn("unavailable", notice)
                self.assertEqual(log.call_count, 2)
                self.assertFalse(log.call_args.args[1]["available"])


if __name__ == "__main__":
    unittest.main()
