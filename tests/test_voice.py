import math
import struct
import unittest

from openskydive.voice import (
    chunk_level, is_stop_utterance, tapped_chunks,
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


if __name__ == "__main__":
    unittest.main()
