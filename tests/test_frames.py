import time
import unittest

from openskydive.frames import (
    BackendUnavailable, Frame, FrameProducer, LatestFrameBuffer,
    SyntheticFrameSource, XlibPrivateFrameSource, bgra_to_rgb,
    detect_display_server, encode_png, frame_png, resolve_frame_source,
    wayland_portal_available,
)


class TestFrames(unittest.TestCase):
    def test_synthetic_frame_and_png_roundtrip(self):
        src = SyntheticFrameSource(64, 40)
        frame = src.grab(3)
        self.assertEqual((frame.width, frame.height, frame.seq), (64, 40, 3))
        self.assertIsNotNone(frame.captured)
        self.assertIsNone(frame.owner)
        png = encode_png(frame.width, frame.height, frame.pixels)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(frame_png(frame), png)
        bare = Frame(seq=0, timestamp=0.0, width=1, height=1, source="x")
        self.assertIsNone(bare.captured)
        self.assertIsNone(bare.owner)

    def test_detect_display_server_env_precedence(self):
        self.assertEqual(detect_display_server(
            {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}), "wayland")
        self.assertEqual(detect_display_server(
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}), "wayland")
        self.assertEqual(detect_display_server({"DISPLAY": ":0"}), "x11")
        self.assertEqual(detect_display_server(
            {"XDG_SESSION_TYPE": "x11"}), "x11")
        self.assertEqual(detect_display_server({}), "none")
        self.assertEqual(detect_display_server({"DISPLAY": ""}), "none")
        self.assertEqual(detect_display_server(
            lambda key: {"WAYLAND_DISPLAY": "w"}.get(key)), "wayland")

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

    def test_strict_auto_without_graphical_session_raises(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(BackendUnavailable) as ctx:
                resolve_frame_source("auto", strict=True)
            self.assertEqual(
                str(ctx.exception),
                "no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)")

    def test_private_resolution_never_falls_back(self):
        import os
        from unittest.mock import MagicMock, patch
        from openskydive.privacy import CaptureScope, TargetBinding
        binding = TargetBinding(pid=42, start_time=100, name="FixtureApp")
        scope = CaptureScope(binding=binding)

        # No graphical session: clear refusal, no synthetic fallback.
        with patch.dict(os.environ, {}, clear=True):
            for kind in ("auto", "x11", "wayland", "portal"):
                with self.assertRaises(BackendUnavailable) as ctx:
                    resolve_frame_source(kind, private_scope=scope, strict=True)
                self.assertEqual(
                    str(ctx.exception),
                    "no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)")

        with patch.dict(os.environ, {"DISPLAY": ":99"}, clear=True):
            with self.assertRaises(BackendUnavailable):
                resolve_frame_source("synthetic", private_scope=scope)

        # X11 private uses Composite/Damage source, never the public tool path.
        fake_x = MagicMock(name="XlibPrivateFrameSource")
        with patch.dict(os.environ, {"DISPLAY": ":99"}, clear=True), \
                patch("openskydive.frames.XlibPrivateFrameSource",
                      return_value=fake_x) as x_cls, \
                patch("openskydive.frames.x11_frame_source",
                      side_effect=AssertionError("must not use public x11")), \
                patch("openskydive.frames.SyntheticFrameSource",
                      side_effect=AssertionError("must not use synthetic")):
            src, notice = resolve_frame_source("auto", private_scope=scope)
            self.assertIs(src, fake_x)
            self.assertIn("private", notice.lower())
            x_cls.assert_called_once_with(binding=binding)

        # X11 capability refusal propagates instead of falling back.
        with patch.dict(os.environ, {"DISPLAY": ":99"}, clear=True), \
                patch("openskydive.frames.XlibPrivateFrameSource",
                      side_effect=BackendUnavailable("cap refusal")), \
                patch("openskydive.frames.x11_frame_source",
                      side_effect=AssertionError("must not fallback")), \
                patch("openskydive.frames.SyntheticFrameSource",
                      side_effect=AssertionError("must not fallback")):
            with self.assertRaises(BackendUnavailable):
                resolve_frame_source("x11", private_scope=scope)

        # Wayland private uses the window-only portal, never grim/synthetic.
        fake_portal = MagicMock(name="PortalFrameSource")
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"},
                        clear=True), \
                patch("openskydive.portal.PortalFrameSource",
                      return_value=fake_portal) as portal_cls, \
                patch("openskydive.frames.wayland_frame_source",
                      side_effect=AssertionError("must not use grim")), \
                patch("openskydive.frames.SyntheticFrameSource",
                      side_effect=AssertionError("must not use synthetic")):
            src, notice = resolve_frame_source("auto", private_scope=scope)
            self.assertIs(src, fake_portal)
            self.assertIn("private", notice.lower())
            portal_cls.assert_called_once_with(private=True, target=binding)

            src2, _ = resolve_frame_source("wayland", private_scope=scope)
            self.assertIs(src2, fake_portal)
            self.assertEqual(portal_cls.call_count, 2)

    def test_private_x11_missing_libs_capability_refusal(self):
        import ctypes
        from unittest.mock import patch
        with patch.object(ctypes, "CDLL", side_effect=OSError("missing")):
            with self.assertRaises(BackendUnavailable) as ctx:
                XlibPrivateFrameSource()
        self.assertEqual(
            str(ctx.exception),
            "Private mode needs the X Composite and Damage extensions for X11 capture")

    def test_private_x11_capability_check_and_short_refusal(self):
        import ctypes
        from unittest.mock import MagicMock
        src = object.__new__(XlibPrivateFrameSource)
        src._ctypes = ctypes
        src._x11 = MagicMock()
        src._xcomposite = MagicMock()
        src._xdamage = MagicMock()
        src._damage_event_base = None
        src._x11.XQueryExtension.return_value = 1

        def query_version(major, minor):
            def _impl(dpy, pmaj, pmin):
                pmaj._obj.value = major
                pmin._obj.value = minor
                return 1
            return _impl

        src._xcomposite.XCompositeQueryVersion.side_effect = query_version(0, 4)
        src._xdamage.XDamageQueryVersion.side_effect = query_version(1, 1)
        src._xdamage.XDamageQueryExtension.return_value = 1
        self.assertTrue(src._check_capabilities(object()))

        src._xcomposite.XCompositeQueryVersion.side_effect = query_version(0, 3)
        self.assertFalse(src._check_capabilities(object()))
        src._xcomposite.XCompositeQueryVersion.side_effect = query_version(0, 4)
        src._xdamage.XDamageQueryVersion.side_effect = query_version(1, 0)
        self.assertFalse(src._check_capabilities(object()))
        src._xdamage.XDamageQueryVersion.side_effect = query_version(1, 1)
        src._x11.XQueryExtension.return_value = 0
        self.assertFalse(src._check_capabilities(object()))

        # Short refusal when the private capture stage knows capability is absent.
        src.binding = None
        src.window_id = None
        src._private_ok = None
        src._dpy = None
        with self.assertRaises(BackendUnavailable) as ctx:
            src.grab(0)
        self.assertEqual(str(ctx.exception),
                         "Private mode without a bound target")
        from openskydive.privacy import TargetBinding
        src.binding = TargetBinding(pid=1, start_time=2)
        src._private_ok = False
        src._dpy = object()
        with self.assertRaises(BackendUnavailable) as ctx:
            src.grab(0)
        self.assertEqual(str(ctx.exception), "no Composite or Damage")

    def test_private_x11_open_capability_refusal_closes_display(self):
        from unittest.mock import MagicMock
        src = object.__new__(XlibPrivateFrameSource)
        src._ctypes = __import__("ctypes")
        src._x11 = MagicMock()
        src._xcomposite = MagicMock()
        src._xdamage = MagicMock()
        src._damage_event_base = None
        src._dpy = None
        src._private_ok = None
        src._redirected = set()
        src._damages = {}
        src._error_handler = None
        src._display_name = None
        src._screen_index = 0
        src._x11.XInitThreads.return_value = 1
        src._x11.XOpenDisplay.return_value = 1234
        src._setup_prototypes = lambda: None
        src._install_error_handler = lambda: None
        src._check_capabilities = lambda dpy: False
        with self.assertRaises(BackendUnavailable) as ctx:
            src._open()
        self.assertEqual(
            str(ctx.exception),
            "Private mode needs the X Composite and Damage extensions for X11 capture")
        self.assertIsNone(src._dpy)
        src._x11.XCloseDisplay.assert_called_once_with(1234)

    def test_private_x11_canvas_composition_pure(self):
        from openskydive.privacy import TargetBinding
        src = object.__new__(XlibPrivateFrameSource)
        src.binding = TargetBinding(pid=42, start_time=100)
        windows = [{"window_id": 1, "rect": (10, 10, 4, 3),
                    "on_screen": True}]
        red = bytes([255, 0, 0]) * (4 * 3)
        w, h, rgb, plan = src._compose_private_canvas(
            (40, 30), windows, [(1, red, 4, 3)])
        self.assertEqual((w, h), (20, 19))
        self.assertEqual(len(rgb), w * h * 3)
        self.assertEqual(plan.region, (2, 2, 20, 19))

        def pixel(x, y):
            i = (y * w + x) * 3
            return tuple(rgb[i:i + 3])

        self.assertEqual(pixel(0, 0), (0, 0, 0))
        self.assertEqual(pixel(8, 8), (255, 0, 0))
        self.assertEqual(pixel(11, 10), (255, 0, 0))
        self.assertEqual(pixel(12, 8), (0, 0, 0))

        with self.assertRaises(BackendUnavailable) as ctx:
            src._compose_private_canvas(
                (40, 30), windows, [(99, red, 4, 3)])
        self.assertEqual(str(ctx.exception), "window outside the plan")
        with self.assertRaises(BackendUnavailable) as ctx:
            src._compose_private_canvas((40, 30), windows, [])
        self.assertEqual(str(ctx.exception), "no target pixels")
        with self.assertRaises(BackendUnavailable) as ctx:
            src._compose_private_canvas((40, 30), [], [])
        self.assertEqual(str(ctx.exception), "no target window")
        src.binding = None
        with self.assertRaises(BackendUnavailable) as ctx:
            src._compose_private_canvas((40, 30), windows, [])
        self.assertEqual(str(ctx.exception),
                         "Private mode without a bound target")

    def test_private_x11_grab_pipeline_mocked_and_owner_metadata(self):
        from openskydive.privacy import PaintTracker, TargetBinding
        binding = TargetBinding(pid=42, start_time=100, name="FixtureApp")
        src = object.__new__(XlibPrivateFrameSource)
        src.name = XlibPrivateFrameSource.name
        src.binding = binding
        src.window_id = None
        src._private_ok = True
        src._dpy = object()
        src._redirected = set()
        src._damages = {}
        src._damage_event_base = None
        src._paint = PaintTracker()
        windows = [{"window_id": 1, "rect": (10, 10, 4, 3),
                    "on_screen": True}]
        src._screen_geometry = lambda dpy: (40, 30)
        src._target_windows = lambda dpy: windows

        def redirect(dpy, win, w, h):
            src._paint.track(win, (0, 0, w, h), (w, h))
            src._paint.on_damage(win, (0, 0, w, h))

        src._redirect_and_damage = redirect
        src._pump_events = lambda dpy: None
        src._read_window_rgb = lambda dpy, win: (
            bytes([255, 0, 0]) * (4 * 3), 4, 3)
        frame = src.grab(5)
        self.assertEqual((frame.seq, frame.width, frame.height), (5, 20, 19))
        self.assertEqual(frame.owner, binding)
        self.assertIsNotNone(frame.captured)
        self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(frame.source, XlibPrivateFrameSource.name)
        self.assertEqual(frame.pixels[((8 * 20) + 8) * 3:][:3],
                         b"\xff\x00\x00")


if __name__ == "__main__":
    unittest.main()
