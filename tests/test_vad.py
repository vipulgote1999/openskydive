import math
import struct
import unittest

from openskydive.utterance import SILENCE_DBFS, clean_transcript, heard_speech
from openskydive.vad import EnergyVAD, rms_dbfs


def _tone(amplitude=8000, n=480, freq=220.0, rate=16000):
    """n samples (~30 ms at 16 kHz) of a voiced-ish tone."""
    out = []
    for i in range(n):
        out.append(int(amplitude * math.sin(2 * math.pi * freq * i / rate)))
    return struct.pack(f"<{n}h", *out)


def _silence(n=480):
    return b"\x00\x00" * n


class TestEnergyVAD(unittest.TestCase):
    def test_rms_dbfs_silence_and_tone(self):
        self.assertEqual(rms_dbfs(b""), -120.0)
        self.assertEqual(rms_dbfs(_silence(100)), -120.0)
        self.assertGreater(rms_dbfs(_tone()), -40.0)

    def test_opens_after_start_and_closes_only_after_hangover(self):
        vad = EnergyVAD(rate=16000)
        events = []
        # 120 ms speech (~4 x 30 ms) opens
        for _ in range(4):
            events += vad.feed(_tone(), emit_speech=False)
        self.assertEqual([e.kind for e in events], ["start"])
        # 300 ms silence (<500 ms hangover) must NOT end the utterance
        for _ in range(10):
            events += vad.feed(_silence(), emit_speech=False)
        self.assertEqual([e.kind for e in events], ["start"])
        # another 300 ms silence crosses 500 ms and ends it
        for _ in range(10):
            events += vad.feed(_silence(), emit_speech=False)
        kinds = [e.kind for e in events]
        self.assertEqual(kinds.count("end"), 1)
        end = next(e for e in events if e.kind == "end")
        # Whole utterance kept (including pre-roll/speech, trimmed hangover
        # starts at end event but buffer includes the trailing silence).
        self.assertGreaterEqual(len(end.pcm), 4 * 480 * 2)

    def test_short_pause_mid_sentence_is_not_cut(self):
        vad = EnergyVAD(rate=16000)
        ends = []
        for _ in range(5):
            ends += [e for e in vad.feed(_tone(), emit_speech=False)
                     if e.kind == "end"]
        for _ in range(10):  # 300 ms pause
            ends += [e for e in vad.feed(_silence(), emit_speech=False)
                     if e.kind == "end"]
        for _ in range(5):
            ends += [e for e in vad.feed(_tone(), emit_speech=False)
                     if e.kind == "end"]
        self.assertEqual(ends, [])
        for _ in range(20):  # 600 ms silence
            ends += [e for e in vad.feed(_silence(), emit_speech=False)
                     if e.kind == "end"]
        self.assertEqual(len(ends), 1)
        # Both speech halves are inside the single utterance.
        self.assertGreaterEqual(len(ends[0].pcm), 10 * 480 * 2)

    def test_continuous_speech_not_split_at_three_seconds(self):
        # Previously GUI cut every 3 s regardless of speech.  Five seconds
        # of continuous speech must stay one utterance ending only after
        # hangover silence.
        vad = EnergyVAD(rate=16000)
        ends = []
        chunk = _tone(n=1600, freq=180.0)  # 100 ms chunk
        for _ in range(50):  # 5 s continuous
            ends += [e for e in vad.feed(chunk, emit_speech=False)
                     if e.kind == "end"]
        self.assertEqual(ends, [])
        for _ in range(6):  # 600 ms silence
            ends += [e for e in vad.feed(_silence(1600), emit_speech=False)
                     if e.kind == "end"]
        self.assertEqual(len(ends), 1)
        self.assertGreaterEqual(len(ends[0].pcm), 5 * 16000 * 2)

    def test_steady_noise_escape_closes_utterance_without_silence(self):
        vad = EnergyVAD(rate=16000)
        loud = _tone(amplitude=12000, n=480)
        soft = _tone(amplitude=1500, n=480)  # ~18 dB below loud, above floor
        events = []
        for _ in range(4):
            events += vad.feed(loud, emit_speech=False)
        self.assertEqual([e.kind for e in events], ["start"])
        # Steady low-level tone for ~900 ms (>750 ms escape) closes it
        for _ in range(30):
            events += vad.feed(soft, emit_speech=False)
        self.assertEqual([e.kind for e in events].count("end"), 1)

    def test_max_utterance_bounds_continuous_speech(self):
        vad = EnergyVAD(rate=16000, max_utterance_s=0.5)
        ends = []
        chunk = _tone(n=1600)
        for _ in range(10):
            ends += [e for e in vad.feed(chunk, emit_speech=False)
                     if e.kind == "end"]
        self.assertGreaterEqual(len(ends), 1)

    def test_flush_returns_open_utterance(self):
        vad = EnergyVAD(rate=16000)
        for _ in range(4):
            vad.feed(_tone(), emit_speech=False)
        evs = vad.flush()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].kind, "end")
        self.assertGreater(len(evs[0].pcm), 0)
        self.assertEqual(vad.flush(), [])


class TestUtteranceCleanup(unittest.TestCase):
    def test_clean_transcript_strips_noise_tags(self):
        self.assertEqual(clean_transcript("[BLANK_AUDIO]"), "")
        self.assertEqual(clean_transcript("(coughing) ♪ ♪ [noise]"), "")
        self.assertEqual(
            clean_transcript("[BLANK_AUDIO] open the browser (coughing)"),
            "open the browser")
        self.assertEqual(clean_transcript("♪ click save ♪"), "click save")

    def test_heard_speech_rejects_silence(self):
        self.assertFalse(heard_speech(b"", 16000))
        self.assertFalse(heard_speech(_silence(16000), 16000))
        self.assertTrue(heard_speech(_tone() * 10, 16000))


if __name__ == "__main__":
    unittest.main()
