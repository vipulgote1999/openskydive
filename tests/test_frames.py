import time
import unittest

from openskydive.frames import (
    BackendUnavailable, FrameProducer, LatestFrameBuffer, SyntheticFrameSource,
    bgra_to_rgb, encode_png, frame_png, resolve_frame_source,
    wayland_portal_available,
)


class TestFrames(unittest.TestCase):
    def test_synthetic_frame_and_png_roundtrip(self):
        src = SyntheticFrameSource(64, 40)
        frame = src.grab(3)
        self.assertEqual((frame.width, frame.height, frame.seq), (64, 40, 3))
        png = encode_png(frame.width, frame.height, frame.pixels)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(frame_png(frame), png)

    def test_bgra_to_rgb_conversion(self):
        # Two BGRA pixels: (B,G,R,A) = (10,20,30,255), (40,50,60,255)
        bgra = bytes([10, 20, 30, 255, 40, 50, 60, 255])
        self.assertEqual(bgra_to_rgb(bgra, 2, 1),
                         bytes([30, 20, 10, 60, 50, 40]))
        with self.assertRaises(ValueError):
            bgra_to_rgb(b"\x00" * 4, 2, 1)

    def test_grim_argv_default_and_named_output(self):
        import os
        from openskydive.frames import grim_argv
        self.assertEqual(grim_argv(""), ["grim", "{out}"])
        self.assertEqual(grim_argv("HDMI-A-1"),
                         ["grim", "-o", "HDMI-A-1", "{out}"])
        saved = os.environ.get("OPENSKYDIVE_WAYLAND_OUTPUT")
        os.environ["OPENSKYDIVE_WAYLAND_OUTPUT"] = "DP-1"
        try:
            self.assertEqual(grim_argv(), ["grim", "-o", "DP-1", "{out}"])
        finally:
            if saved is None:
                os.environ.pop("OPENSKYDIVE_WAYLAND_OUTPUT", None)
            else:
                os.environ["OPENSKYDIVE_WAYLAND_OUTPUT"] = saved

    def test_xlib_screen_env_parse_error(self):
        import os
        from openskydive.frames import BackendUnavailable, XlibFrameSource
        saved = os.environ.get("OPENSKYDIVE_X11_SCREEN")
        os.environ["OPENSKYDIVE_X11_SCREEN"] = "abc"
        try:
            with self.assertRaises(BackendUnavailable):
                XlibFrameSource()
        finally:
            if saved is None:
                os.environ.pop("OPENSKYDIVE_X11_SCREEN", None)
            else:
                os.environ["OPENSKYDIVE_X11_SCREEN"] = saved

    def test_synthetic_pixels_unchanged_after_optimisation(self):
        src = SyntheticFrameSource(320, 200)
        px = src.grab(0).pixels

        def pix(x, y):
            i = (y * 320 + x) * 3
            return tuple(px[i:i + 3])

        self.assertEqual(pix(0, 0), (0, 0, 128))
        self.assertEqual(pix(319, 199), ((319 * 255) // 320, (199 * 255) // 200, 128))
        self.assertEqual(pix(0, 15), (255, 255, 255))    # moving box at seq 0
        self.assertEqual(pix(39, 29), (255, 255, 255))
        self.assertNotEqual(pix(100, 15), (255, 255, 255))
        self.assertEqual(len(px), 320 * 200 * 3)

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

    def test_request_frame_wakes_producer_early(self):
        # Adaptive frame wait: after an action the session asks the producer
        # for an early frame instead of waiting out the rest of a slow tick.
        buf = LatestFrameBuffer()
        prod = FrameProducer(SyntheticFrameSource(32, 20), buf, fps=1)
        prod.start()
        try:
            first = buf.get_latest(timeout=1.0)
            self.assertIsNotNone(first)
            t0 = time.monotonic()
            prod.request_frame()
            newer = buf.get_newer_than(first.seq, timeout=0.5)
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(newer)
            self.assertGreater(newer.seq, first.seq)
            self.assertLess(elapsed, 0.3)
        finally:
            prod.stop(); prod.join(timeout=2)

    def test_producer_join_after_stop_does_not_raise(self):
        # Regression: FrameProducer._stop (an Event) used to shadow
        # threading.Thread._stop(), so join() raised
        # TypeError: 'Event' object is not callable in every session
        # finally-block. join() must complete cleanly after stop().
        buf = LatestFrameBuffer()
        prod = FrameProducer(SyntheticFrameSource(16, 16), buf, fps=200)
        prod.start()
        time.sleep(0.05)
        prod.stop()
        prod.join(timeout=2)
        self.assertFalse(prod.is_alive())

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
