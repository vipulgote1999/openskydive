"""Live X11/Tk tests — opt-in only.

Run with a real (or virtual) X display, e.g.:

    Xvfb :99 -ac -screen 0 800x600x24 &
    DISPLAY=:99 OPENSKYDIVE_LIVE_X11=1 python3 -m unittest tests.test_live_x11 -v

Skipped unless OPENSKYDIVE_LIVE_X11=1, DISPLAY is set, and the tools
(xdotool, scrot, xterm, tkinter) are present — so headless CI skips.
"""
import os
import shutil
import subprocess
import time
import unittest
from tempfile import TemporaryDirectory

LIVE = (os.environ.get("OPENSKYDIVE_LIVE_X11") == "1"
        and bool(os.environ.get("DISPLAY"))
        and all(shutil.which(t) for t in ("xdotool", "scrot", "xterm")))

try:
    import tkinter  # noqa: F401
    HAVE_TK = True
except Exception:
    HAVE_TK = False


def _shot(path):
    subprocess.run(["scrot", path], check=True, timeout=15)
    return os.path.getsize(path)


@unittest.skipUnless(LIVE, "live X11 test: set OPENSKYDIVE_LIVE_X11=1 and DISPLAY")
class TestLiveX11(unittest.TestCase):
    def test_x11_backend_types_into_real_xterm(self):
        from openskydive.actions import Action
        from openskydive.input_backends import ActionExecutor, resolve_input_backend

        backend, _ = resolve_input_backend("x11")
        ex = ActionExecutor(backend, cursor_speed=4.0)
        with TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
            try:
                time.sleep(2.5)
                ex.execute(Action("click", {"x": 200, "y": 150}))
                ex.execute(Action("type",
                                  {"text": f"echo openskydive-live > {proof}"}))
                ex.execute(Action("key", {"keys": ["Return"]}))
                deadline = time.time() + 5
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof), "xterm received no typed command")
                self.assertEqual(open(proof).read().strip(), "openskydive-live")
            finally:
                term.terminate()

    def test_x11_capture_returns_real_png(self):
        from openskydive.frames import resolve_frame_source

        src, _ = resolve_frame_source("x11")
        frame = src.grab(0)
        self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(frame.encoded), 100)


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk test needs display + tkinter")
class TestLiveTkOverlay(unittest.TestCase):
    def test_overlay_draws_and_stop_button_fires(self):
        from openskydive.overlay import TkOverlay

        stopped = []
        with TemporaryDirectory() as d:
            before = _shot(os.path.join(d, "before.png"))
            ov = TkOverlay(on_stop=lambda: stopped.append(True))
            try:
                ov.show_text("Live overlay test")
                ov.annotate(100, 60, 30, "here")
                time.sleep(0.8)
                after = _shot(os.path.join(d, "after.png"))
            finally:
                ov._stop_button.invoke()
                ov.close()
            self.assertNotEqual(before, after)
            self.assertEqual(stopped, [True])


    def test_overlay_style_change_visible_in_screenshot(self):
        from openskydive.overlay import TkOverlay
        overlay = TkOverlay()
        try:
            with TemporaryDirectory() as d:
                before = os.path.join(d, "before.png")
                after = os.path.join(d, "after.png")
                overlay.show_text("style proof")
                overlay.pump()
                time.sleep(0.5)
                _shot(before)
                overlay.set_style(bg="#ff0000", fg="#ffffff", font_size=24)
                overlay.pump()
                time.sleep(0.5)
                _shot(after)
                self.assertEqual(overlay.bg, "#ff0000")
                self.assertNotEqual(open(before, "rb").read(),
                                    open(after, "rb").read())
        finally:
            overlay.close()


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk XShape transparency test needs display + tkinter")
class TestLiveTkOverlayTransparency(unittest.TestCase):
    """XShape transparency (F5): the fullscreen overlay window must be
    shaped to only its drawn marks — desktop pixels outside drawings
    (and outside the stop button) stay pixel-identical, while the
    annotation itself is visible."""

    def test_desktop_pixels_outside_drawings_unchanged(self):
        from openskydive.frames import XlibFrameSource
        from openskydive.overlay import TkOverlay

        src = XlibFrameSource()
        before = src.grab(0)
        w, h = before.width, before.height
        self.assertGreater(w, 800)

        def px(frame, x, y):
            i = (y * w + x) * 3
            return frame.pixels[i:i + 3]

        def region_same(a, b, x0, x1, y0, y1, step=7):
            return all(px(a, x, y) == px(b, x, y)
                       for x in range(x0, x1, step)
                       for y in range(y0, y1, step))

        ov = TkOverlay()
        try:
            ov.pump()
            time.sleep(0.5)
            ov.pump()
            created = src.grab(1)
            # Nothing drawn yet: everything above the stop-button strip
            # (bottom ~120 px) must be pixel-identical to the bare desktop.
            self.assertTrue(
                region_same(before, created, 0, w, 0, h - 120),
                "overlay window covers desktop pixels outside drawings")

            # Per-glyph caption shaping: glyphs visible, but the
            # inter-word space column stays transparent (desktop
            # pixels identical) — whole-string bbox shaping would
            # paint the canvas background across the entire band.
            ov.show_text("WWWW WWWW")
            ov.pump()
            time.sleep(0.5)
            ov.pump()
            captioned = src.grab(15)
            band_changed = any(
                px(before, x, y) != px(captioned, x, y)
                for x in range(12, 220) for y in range(26, 40))
            self.assertTrue(band_changed, "caption glyphs not visible")
            gap_columns = [
                x for x in range(12, 220)
                if all(px(before, x, y) == px(captioned, x, y)
                       for y in range(26, 40))]
            self.assertTrue(gap_columns,
                            "no transparent inter-word gap column in caption")

            ov.annotate(200, 200, 30, "here")
            ov.pump()
            time.sleep(0.5)
            ov.pump()
            drawn = src.grab(2)
            # Far from the annotation: still identical to bare desktop.
            self.assertTrue(
                region_same(before, drawn, 600, w, 0, 300),
                "desktop pixels far from annotation changed")
            # Inside the annotation bbox: the oval/label must be visible.
            near_differs = any(
                px(before, x, y) != px(drawn, x, y)
                for x in range(165, 240, 3) for y in range(165, 240, 3))
            self.assertTrue(near_differs, "annotation not visible in capture")
            # Glyph-perfect shaping: bbox corners and the hollow center
            # of the ring are NOT shaped — desktop pixels there are
            # unchanged (bounding-box shaping would paint over them).
            for (gx, gy) in [(172, 172), (228, 172), (172, 228), (228, 228),
                             (200, 200)]:
                self.assertEqual(
                    px(before, gx, gy), px(drawn, gx, gy),
                    f"glyph-perfect shape leaked at ({gx},{gy})")
        finally:
            ov.close()


class _ClickListener:
    """Raw-X11 window under the overlay recording ButtonPress events
    (root-space coordinates), proving input-shape click-through."""

    def __init__(self):
        import ctypes
        self._ct = ctypes
        x11 = ctypes.CDLL("libX11.so.6")
        self._x11 = x11
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._dpy = x11.XOpenDisplay(None)
        assert self._dpy, "XOpenDisplay failed"
        x11.XDefaultScreen.restype = ctypes.c_int
        x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x11.XRootWindow.restype = ctypes.c_ulong
        x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        root = x11.XRootWindow(self._dpy, x11.XDefaultScreen(self._dpy))
        x11.XCreateSimpleWindow.restype = ctypes.c_ulong
        x11.XCreateSimpleWindow.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
            ctypes.c_ulong, ctypes.c_ulong]
        self._win = x11.XCreateSimpleWindow(
            self._dpy, root, 0, 0, 1280, 800, 0, 0, 0xFFFFFF)
        x11.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                     ctypes.c_long]
        x11.XSelectInput(self._dpy, self._win, 1 << 2)  # ButtonPressMask
        x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XMapWindow(self._dpy, self._win)
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XFlush(self._dpy)
        x11.XPending.restype = ctypes.c_int
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.events: list[tuple[int, int]] = []

    def poll(self):
        buf = self._ct.create_string_buffer(192)
        while self._x11.XPending(self._dpy) > 0:
            self._x11.XNextEvent(self._dpy, buf)
            raw = buf.raw
            if int.from_bytes(raw[0:4], "little", signed=True) == 4:  # ButtonPress
                x_root = int.from_bytes(raw[72:76], "little", signed=True)
                y_root = int.from_bytes(raw[76:80], "little", signed=True)
                self.events.append((x_root, y_root))

    def close(self):
        try:
            self._x11.XDestroyWindow.argtypes = [self._ct.c_void_p,
                                                 self._ct.c_ulong]
            self._x11.XDestroyWindow(self._dpy, self._win)
            self._x11.XCloseDisplay.argtypes = [self._ct.c_void_p]
            self._x11.XCloseDisplay(self._dpy)
        except Exception:
            pass


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk hosted-panel test needs display + tkinter")
class TestLiveTkHostedPanel(unittest.TestCase):
    def test_hosted_toplevel_executes_instruction(self):
        # In-app hosting (F15): ControlWindow(parent=host) embeds as a
        # Toplevel under the host root/mainloop and runs instructions.
        import tkinter as tk
        from openskydive.gui import ControlWindow, GuiController

        class StubSession:
            def __init__(self):
                self.ran = []

            def run_instruction(self, text, input_mode="text"):
                self.ran.append(text)
                return text

            def stop(self):
                pass

            def set_cursor_speed(self, speed):
                pass

        host = tk.Tk()
        stub = StubSession()
        win = ControlWindow(GuiController(stub), parent=host)
        try:
            self.assertIsInstance(win.root, tk.Toplevel)
            win._entry.insert(0, "click at 42,77")
            win._run_button.invoke()
            deadline = time.time() + 5
            while stub.ran == [] and time.time() < deadline:
                host.update()
                time.sleep(0.05)
            self.assertEqual(stub.ran, ["click at 42,77"])
        finally:
            win.close()
            host.destroy()


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk XShape click-through test needs display + tkinter")
class TestLiveTkOverlayClickThrough(unittest.TestCase):
    def test_transparent_region_clicks_through_button_still_works(self):
        from openskydive.overlay import TkOverlay

        listener = _ClickListener()
        stopped = []
        ov = TkOverlay(on_stop=lambda: stopped.append(True))
        try:
            ov.pump()
            time.sleep(0.5)
            ov.pump()
            listener.poll()

            def click_and_pump(x, y, settle=2.0):
                subprocess.run(["xdotool", "mousemove", str(x), str(y),
                                "click", "1"], timeout=10)
                deadline = time.time() + settle
                while time.time() < deadline:
                    ov.pump()
                    listener.poll()
                    time.sleep(0.05)

            # 1. Transparent region: listener window beneath receives it.
            click_and_pump(200, 180)
            self.assertTrue(
                any(abs(x - 200) <= 2 and abs(y - 180) <= 2
                    for x, y in listener.events),
                f"transparent-region click did not reach window beneath: {listener.events}")
            self.assertEqual(stopped, [])

            # 2. Stop-button rect: overlay button receives it, listener doesn't.
            listener.events.clear()
            btn = ov._stop_button
            bx = btn.winfo_rootx() + btn.winfo_width() // 2
            by = btn.winfo_rooty() + btn.winfo_height() // 2
            click_and_pump(bx, by)
            self.assertEqual(stopped, [True],
                             "stop button did not receive its click")
            self.assertFalse(
                any(abs(x - bx) <= 3 and abs(y - by) <= 3
                    for x, y in listener.events),
                f"button click leaked through to window beneath: {listener.events}")
        finally:
            ov.close()
            listener.close()


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk control-window test needs display + tkinter")
class TestLiveTkControlWindow(unittest.TestCase):
    def test_run_stop_and_speed_wiring(self):
        from openskydive.gui import ControlWindow, GuiController

        class StubSession:
            def __init__(self):
                self.ran = []
                self.stopped = 0
                self.speeds = []

            def run_instruction(self, text, input_mode="text"):
                self.ran.append(text)
                return text

            def stop(self):
                self.stopped += 1

            def set_cursor_speed(self, speed):
                self.speeds.append(speed)

        stub = StubSession()
        win = ControlWindow(GuiController(stub))
        try:
            win._entry.insert(0, "click at 42,77")
            win._run_button.invoke()
            deadline = time.time() + 5
            while stub.ran == [] and time.time() < deadline:
                win.root.update()
                time.sleep(0.05)
            self.assertEqual(stub.ran, ["click at 42,77"])
            win._stop_button.invoke()
            self.assertGreaterEqual(stub.stopped, 1)
            win._speed_var.set(3.0)
            win._on_speed()
            self.assertEqual(stub.speeds[-1], 3.0)
        finally:
            win.close()


@unittest.skipUnless(LIVE and HAVE_TK, "live Tk floating widget test needs display + tkinter")
class TestLiveFloatingWidget(unittest.TestCase):
    def test_widget_top_center_ticks_and_drags(self):
        import tkinter as tk
        from types import SimpleNamespace

        from openskydive.widget import TOP_PAD, FloatingStatusWidget

        root = tk.Tk()
        widget = None
        try:
            root.withdraw()
            widget = FloatingStatusWidget(root)
            root.update_idletasks()
            root.update()
            self.assertTrue(widget.top.attributes("-topmost"))
            self.assertEqual(widget.top.winfo_rooty(), TOP_PAD)
            sw = root.winfo_screenwidth()
            center = widget.top.winfo_rootx() + widget.width / 2
            self.assertLessEqual(abs(center - sw / 2), 2)
            widget.set_status("● Running…", busy=True)
            widget.tick()
            widget.tick()
            root.update()
            x0, y0 = widget.top.winfo_rootx(), widget.top.winfo_rooty()
            widget._on_press(SimpleNamespace(x_root=x0 + 30, y_root=y0 + 10))
            widget._on_motion(SimpleNamespace(x_root=x0 + 130,
                                              y_root=y0 + 110))
            root.update()
            self.assertTrue(widget.user_moved)
            self.assertEqual(
                (widget.top.winfo_rootx(), widget.top.winfo_rooty()),
                (x0 + 100, y0 + 100))
        finally:
            if widget is not None:
                widget.close()
            root.destroy()

    def test_tk_overlay_carries_floating_widget(self):
        from openskydive.overlay import TkOverlay

        ov = TkOverlay()
        try:
            self.assertIsNotNone(ov._widget)
            ov.set_listening(0.5)
            ov.pump()
            self.assertEqual(ov._widget.level, 0.5)
            ov.show_text("widget live")
            ov.pump()
            self.assertEqual(ov._widget.text, "widget live")
            self.assertTrue(ov._widget.busy)
        finally:
            ov.close()


@unittest.skipUnless(LIVE, "live global-grab test needs X11 + xdotool + xterm")
class TestLiveGlobalGrab(unittest.TestCase):
    def test_global_escape_captured_while_xterm_focused(self):
        from openskydive.globalkey import start_global_watcher
        from openskydive.session import EscEscDetector

        class StubSession:
            def __init__(self):
                self.detector = EscEscDetector(window=2.0)
                self.stopped = False

            def handle_key(self, key):
                if self.detector.feed(key):
                    self.stopped = True
                    return True
                return False

            def stop(self):
                self.stopped = True

        stub = StubSession()
        watcher = start_global_watcher(stub)
        self.assertIsNotNone(watcher, "global grab watcher failed to start")
        term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
        try:
            time.sleep(2.0)
            subprocess.run(["xdotool", "mousemove", "200", "150", "click", "1"],
                           timeout=10)
            time.sleep(0.3)
            subprocess.run(["xdotool", "key", "Escape"], timeout=10)
            time.sleep(0.3)
            self.assertFalse(stub.stopped)  # single Esc must not stop
            subprocess.run(["xdotool", "key", "Escape"], timeout=10)
            deadline = time.time() + 5
            while time.time() < deadline and not stub.stopped:
                time.sleep(0.1)
            self.assertTrue(stub.stopped, "global Esc-Esc was not captured")
        finally:
            watcher.stop_watching()
            term.terminate()


@unittest.skipUnless(
    LIVE and os.environ.get("OPENSKYDIVE_LIVE_X11_2SCREEN") == "1",
    "needs a 2-screen Xvfb wrapper (screen0 800x600, screen1 640x480)")
class TestLiveX11SecondScreen(unittest.TestCase):
    def test_capture_second_screen_geometry(self):
        from openskydive.frames import XlibFrameSource

        src = XlibFrameSource(screen_index=1)
        frame = src.grab(0)
        self.assertEqual((frame.width, frame.height), (640, 480))
        self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))


@unittest.skipUnless(
    LIVE and os.environ.get("OPENSKYDIVE_LIVE_X11_DRAG") == "1"
    and shutil.which("openbox"),
    "needs 2nd gate OPENSKYDIVE_LIVE_X11_DRAG=1 + openbox (Xvfb wrapper)")
class TestLiveX11Drag(unittest.TestCase):
    def _xterm_geometry(self):
        import re
        out = subprocess.run(["xdotool", "getactivewindow", "getwindowgeometry"],
                             capture_output=True, text=True, timeout=15)
        m = re.search(r"Position: (-?\d+),(-?\d+)", out.stdout)
        g = re.search(r"Geometry: (\d+)x(\d+)", out.stdout)
        self.assertIsNotNone(m, out.stdout + out.stderr)
        self.assertIsNotNone(g, out.stdout + out.stderr)
        return (int(m.group(1)), int(m.group(2)),
                int(g.group(1)), int(g.group(2)))

    def test_xdotool_drag_moves_xterm_under_openbox(self):
        from openskydive.actions import Action
        from openskydive.input_backends import ActionExecutor, resolve_input_backend

        wm = subprocess.Popen(["openbox"])
        term = None
        try:
            time.sleep(2.0)
            term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
            time.sleep(3.0)
            x, y, w, h = self._xterm_geometry()
            backend, _ = resolve_input_backend("x11")
            ex = ActionExecutor(backend, cursor_speed=4.0)
            cx, ty = x + w // 2, y - 12  # titlebar sits above the client origin
            ex.execute(Action("drag", {"x1": cx, "y1": ty,
                                       "x": cx + 120, "y": ty + 80}))
            time.sleep(1.0)
            x2, y2, _w2, _h2 = self._xterm_geometry()
            self.assertTrue(abs(x2 - x) > 40 or abs(y2 - y) > 40,
                            f"xterm did not move: ({x},{y}) -> ({x2},{y2})")
        finally:
            if term is not None:
                term.terminate()
            wm.terminate()


@unittest.skipUnless(
    LIVE, "needs DISPLAY + xdotool/scrot/xterm (see module docstring)")
class TestLiveX11DexterSession(unittest.TestCase):
    def _active(self):
        return subprocess.run(
            ["xdotool", "getactivewindow"], capture_output=True,
            text=True, timeout=10).stdout.strip()

    def _win(self, name):
        out = subprocess.run(
            ["xdotool", "search", "--name", name], capture_output=True,
            text=True, timeout=10).stdout.strip().splitlines()
        return out[0].strip() if out else None

    def test_dexter_bridge_click_transfers_xterm_focus(self):
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from openskydive.frames import XlibFrameSource
        from openskydive.input_backends import X11InputBackend
        from openskydive.providers import DexterProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        bridge = (Path(__file__).resolve().parent.parent
                  / "scripts" / "dexter_bridge.py")
        t1 = subprocess.Popen(
            ["xterm", "-T", "dex-one", "-geometry", "80x24+50+50"])
        t2 = None
        try:
            time.sleep(2.0)
            t2 = subprocess.Popen(
                ["xterm", "-T", "dex-two", "-geometry", "80x24+400+50"])
            time.sleep(2.0)
            win1 = self._win("dex-one")
            self.assertTrue(win1, "first xterm not found")
            self.assertNotEqual(self._active(), win1)
            cx, cy = 290, 215
            with patch.dict(os.environ,
                            {"OPENSKYDIVE_DEXTER_CMD":
                             f"{sys.executable} {bridge}"}):
                provider = DexterProvider()
                session = AgentSession(
                    XlibFrameSource(), X11InputBackend(), provider,
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=2.0,
                                         first_frame_timeout=10.0,
                                         max_steps=2))
                result = session.run_instruction(f"click at {cx}, {cy}")
            self.assertTrue(any("click" in e for e in result.executed),
                            result.events)
            time.sleep(1.0)
            self.assertEqual(self._active(), win1)
        finally:
            t1.terminate()
            if t2 is not None:
                t2.terminate()


@unittest.skipUnless(
    LIVE, "needs DISPLAY + xdotool/scrot/xterm (see module docstring)")
class TestLiveX11RealtimeSession(unittest.TestCase):
    def _active(self):
        return subprocess.run(
            ["xdotool", "getactivewindow"], capture_output=True,
            text=True, timeout=10).stdout.strip()

    def _win(self, name):
        out = subprocess.run(
            ["xdotool", "search", "--name", name], capture_output=True,
            text=True, timeout=10).stdout.strip().splitlines()
        return out[0].strip() if out else None

    def test_audio_chunks_click_transfers_xterm_focus(self):
        import json
        import sys
        from openskydive.frames import XlibFrameSource
        from openskydive.input_backends import X11InputBackend
        from openskydive.providers import RealtimeAudioProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession
        from openskydive.voice import StreamingAudioChunkSource

        tx, ty = 290, 215
        sent = []

        def transport(events):
            sent.extend(events)
            return [{"type": "response.output_item.added",
                     "item": {"type": "function_call", "name": "click",
                              "arguments": json.dumps(
                                  {"kind": "click", "x": tx, "y": ty})}}]

        t1 = subprocess.Popen(
            ["xterm", "-T", "dex-one", "-geometry", "80x24+50+50"])
        t2 = None
        source = None
        try:
            time.sleep(2.0)
            t2 = subprocess.Popen(
                ["xterm", "-T", "dex-two", "-geometry", "80x24+400+50"])
            time.sleep(2.0)
            win1 = self._win("dex-one")
            self.assertTrue(win1, "first xterm not found")
            self.assertNotEqual(self._active(), win1)
            script = ("import sys; sys.stdout.buffer.write(b'\\x01\\x02'); "
                      "sys.stdout.buffer.flush()")
            source = StreamingAudioChunkSource(
                [sys.executable, "-c", script])
            self.assertTrue(source.start())
            session = AgentSession(
                XlibFrameSource(), X11InputBackend(),
                RealtimeAudioProvider(transport=transport),
                guard=SafetyGuard(), overlay=None)
            try:
                result = session.run_audio_instruction(source.chunks())
            finally:
                source.close()
            self.assertTrue(any("click" in e for e in result.executed),
                            result.events)
            self.assertTrue(any(e["type"] == "input_audio_buffer.append"
                                for e in sent))
            time.sleep(1.0)
            self.assertEqual(self._active(), win1)
        finally:
            if source is not None:
                source.close()
            t1.terminate()
            if t2 is not None:
                t2.terminate()


@unittest.skipUnless(
    LIVE, "needs DISPLAY + xdotool/scrot/xterm (see module docstring)")
class TestLiveX11VoiceStreamEarlyAction(unittest.TestCase):
    def test_early_action_on_partial_before_final_transcript(self):
        import sys
        from openskydive.frames import XlibFrameSource
        from openskydive.input_backends import X11InputBackend
        from openskydive.providers import MockProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig
        from openskydive.voice import StreamingSpeechInput

        term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
        source = None
        try:
            with TemporaryDirectory() as d:
                proof = os.path.join(d, "proof.txt")
                script = ("import sys,time; "
                          f"print('type echo voice-x11 > {proof}', flush=True); "
                          "time.sleep(30); "
                          f"print('type echo voice-x11 > {proof}', flush=True)")
                source = StreamingSpeechInput([sys.executable, "-c", script])
                self.assertTrue(source.start())
                partial = source.next_partial(timeout=10)
                self.assertEqual(partial, f"type echo voice-x11 > {proof}")
                session = AgentSession(
                    XlibFrameSource(), X11InputBackend(), MockProvider(),
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=2.0,
                                         first_frame_timeout=10.0))
                time.sleep(2.0)
                result = session.run_instruction(partial)
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "no typed command from early partial action")
                self.assertEqual(open(proof).read().strip(), "voice-x11")
        finally:
            if source is not None:
                source.close()
            term.terminate()


@unittest.skipUnless(
    LIVE, "needs DISPLAY + xdotool/scrot/xterm (see module docstring)")
class TestLiveX11FallbackSession(unittest.TestCase):
    def test_dead_primary_falls_back_to_mock_typing(self):
        from openskydive.frames import XlibFrameSource
        from openskydive.input_backends import X11InputBackend
        from openskydive.providers import (FallbackProvider, MockProvider,
                                           OpenAICompatibleProvider)
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
        try:
            with TemporaryDirectory() as d:
                proof = os.path.join(d, "proof.txt")
                provider = FallbackProvider([
                    OpenAICompatibleProvider(
                        "k", base_url="http://127.0.0.1:9/v1", timeout=2.0),
                    MockProvider()])
                session = AgentSession(
                    XlibFrameSource(), X11InputBackend(), provider,
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=2.0,
                                         first_frame_timeout=10.0))
                time.sleep(2.0)
                result = session.run_instruction(
                    f"type echo fallback-x11 > {proof}")
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "fallback mock typed no command")
                self.assertEqual(open(proof).read().strip(), "fallback-x11")
        finally:
            term.terminate()


if __name__ == "__main__":
    unittest.main()
