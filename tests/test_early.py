import threading
import time
import unittest

from openskydive.early import EarlyTranscriber, early_enabled, check_mode


def _tone(n=480, val=8000):
    import struct
    return struct.pack(f"<{n}h", *([val] * n))


def _silence(n=480):
    return b"\x00\x00" * n


class GatedSTT:
    def __init__(self, text="open the browser", gate=None):
        self.text = text
        self.calls = []
        self.gate = gate

    def transcribe(self, pcm):
        self.calls.append(len(pcm))
        if self.gate is not None:
            self.gate.wait(timeout=2.0)
        return self.text


class TestEarlyTranscriber(unittest.TestCase):
    def test_uses_early_transcript_when_only_quiet_after_pause(self):
        stt = GatedSTT("open the browser")
        early = EarlyTranscriber(stt, rate=16000)
        spoken = bytearray()
        for _ in range(8):  # 240 ms voiced
            chunk = _tone()
            spoken += chunk
            early.feed(chunk, lambda: bytes(spoken))
        # 300 ms quiet crosses pause_ms=250 and starts early STT.
        for _ in range(10):
            chunk = _silence()
            spoken += chunk
            early.feed(chunk, lambda: bytes(spoken))
        self.assertEqual(early.stats.started, 1)
        self.assertTrue(stt.calls)
        text = early.take()
        self.assertEqual(text, "open the browser")
        self.assertEqual(early.stats.used, 1)
        self.assertEqual(early.stats.discarded, 0)

    def test_discards_early_transcript_if_speaker_resumes(self):
        gate = threading.Event()
        stt = GatedSTT("open the browser", gate=gate)
        early = EarlyTranscriber(stt, rate=16000)
        spoken = bytearray()
        for _ in range(8):
            chunk = _tone()
            spoken += chunk
            early.feed(chunk, lambda: bytes(spoken))
        for _ in range(10):
            chunk = _silence()
            spoken += chunk
            early.feed(chunk, lambda: bytes(spoken))
        self.assertEqual(early.stats.started, 1)
        # Speech resumes: snapshot invalidated.
        for _ in range(4):
            chunk = _tone()
            spoken += chunk
            early.feed(chunk, lambda: bytes(spoken))
        self.assertGreaterEqual(early.stats.discarded, 1)
        gate.set()
        self.assertIsNone(early.take())
        self.assertEqual(early.stats.used, 0)

    def test_quiet_room_noise_does_not_start_or_invalidate(self):
        stt = GatedSTT("noise")
        early = EarlyTranscriber(stt, rate=16000)
        quiet = _silence()
        for _ in range(40):
            early.feed(quiet, quiet)
        self.assertEqual(early.stats.started, 0)
        self.assertIsNone(early.take())

    def test_cancel_drops_run(self):
        gate = threading.Event()
        stt = GatedSTT("partial", gate=gate)
        early = EarlyTranscriber(stt, rate=16000)
        buf = bytearray()
        for _ in range(8):
            c = _tone(); buf += c; early.feed(c, lambda: bytes(buf))
        for _ in range(10):
            c = _silence(); buf += c; early.feed(c, lambda: bytes(buf))
        self.assertEqual(early.stats.started, 1)
        gate.set()
        early.cancel()
        self.assertIsNone(early.take())

    def test_modes_and_env_toggle(self):
        self.assertEqual(check_mode(None), "auto")
        self.assertEqual(check_mode("off"), "off")
        with self.assertRaises(ValueError):
            check_mode("sometimes")
        self.assertTrue(early_enabled({}))
        self.assertFalse(early_enabled({"OPENSKYDIVE_STT_EARLY": "0"}))
        self.assertTrue(early_enabled({"OPENSKYDIVE_STT_EARLY": "on"}))


if __name__ == "__main__":
    unittest.main()
