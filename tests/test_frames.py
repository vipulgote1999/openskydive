import time
import unittest

from openskydive.frames import (
    BackendUnavailable, FrameProducer, LatestFrameBuffer, SyntheticFrameSource,
    encode_png, frame_png, resolve_frame_source, wayland_portal_available,
)


class TestFrames(unittest.TestCase):
    def test_synthetic_frame_and_png_roundtrip(self):
        src = SyntheticFrameSource(64, 40)
        frame = src.grab(3)
        self.assertEqual((frame.width, frame.height, frame.seq), (64, 40, 3))
        png = encode_png(frame.width, frame.height, frame.pixels)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(frame_png(frame), png)

    def test_latest_buffer_skips_stale_frames(self):
        buf = LatestFrameBuffer()
        prod = FrameProducer(SyntheticFrameSource(32, 20), buf, fps=200)
        prod.start()
        time.sleep(0.12)
        frame = buf.get_latest(timeout=1.0)
        prod.stop(); prod.join(timeout=2)
        self.assertIsNotNone(frame)
        self.assertGreaterEqual(buf.produced, 5)
        self.assertGreater(buf.skipped, 0)  # continuous feed: planner takes newest

    def test_get_newer_than_waits_for_stream_to_advance(self):
        buf = LatestFrameBuffer()
        prod = FrameProducer(SyntheticFrameSource(32, 20), buf, fps=200)
        prod.start()
        try:
            first = buf.get_latest(timeout=1.0)
            self.assertIsNotNone(first)
            newer = buf.get_newer_than(first.seq, timeout=1.0)
            self.assertIsNotNone(newer)
            self.assertGreater(newer.seq, first.seq)
        finally:
            prod.stop(); prod.join(timeout=2)

    def test_auto_backend_without_display_is_synthetic(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in ("DISPLAY", "WAYLAND_DISPLAY")}
        try:
            src, notice = resolve_frame_source("auto")
            self.assertEqual(src.name, "synthetic")
            self.assertIn("synthetic", notice)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_x11_backend_without_display_fails_clearly(self):
        import os
        saved = os.environ.pop("DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                resolve_frame_source("x11")
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_wayland_portal_probe_is_safe_without_bus(self):
        self.assertIn(wayland_portal_available(), (True, False))


if __name__ == "__main__":
    unittest.main()
