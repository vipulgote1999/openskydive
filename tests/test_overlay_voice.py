import contextlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from openskydive.frames import BackendUnavailable
from openskydive.overlay import (
    HeadlessOverlay, LayerShellOverlay, WaylandOverlay, resolve_overlay,
)
from openskydive.voice import (
    CommandSpeechInput, MicSpeechInput, NullSpeechInput, NullSpeechOutput,
    resolve_speech_input,
)


class TestStopButtonPlacement(unittest.TestCase):
    def test_default_stop_button_pos_is_top_center_not_taskbar(self):
        from openskydive.overlay import stop_button_default_pos

        x, y = stop_button_default_pos(1920, 1080)
        self.assertEqual(x, 960)
        self.assertEqual(y, 56)
        self.assertGreater(y, 14)   # below the floating widget (y=14..50)
        self.assertLess(y, 200)     # not in the dock/taskbar corner


class TestResolveOverlayOrder(unittest.TestCase):
    def test_wayland_auto_prefers_tk_xwayland_over_notify(self):
        # Positioned rendering: on Wayland, after layer-shell fails,
        # Tk (via XWayland DISPLAY) beats text-only notify fallback.
        import os
        from unittest.mock import patch
        import openskydive.overlay as ov

        class FakeTk:
            name = "tk"

            def __init__(self, on_stop=None):
                pass

        saved = {k: os.environ.get(k) for k in ("WAYLAND_DISPLAY", "DISPLAY")}
        os.environ["WAYLAND_DISPLAY"] = "wayland-1"
        os.environ["DISPLAY"] = ":0"
        try:
            with patch.object(ov, "LayerShellOverlay",
                              side_effect=ov.BackendUnavailable("no layer shell")), \
                 patch.object(ov, "TkOverlay", FakeTk), \
                 patch.object(ov, "WaylandOverlay") as notify_cls:
                obj, note = ov.resolve_overlay("auto")
            self.assertIsInstance(obj, FakeTk)
            self.assertIn("tk overlay", note)
            notify_cls.assert_not_called()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class TestOverlay(unittest.TestCase):
    def test_headless_records_events(self):
        ov = HeadlessOverlay()
        ov.show_text("hello")
        ov.annotate(10, 20, 5, "here")
        self.assertEqual([e["kind"] for e in ov.events], ["overlay_text", "annotate"])

    def test_headless_set_listening_emits_event(self):
        ov = HeadlessOverlay()
        ov.set_listening(0.8)
        ov.set_listening(None)
        self.assertEqual(ov.events[-2], {"kind": "listening", "level": 0.8})
        self.assertEqual(ov.events[-1], {"kind": "listening", "level": None})

    def test_headless_set_style_validates_and_records(self):
        ov = HeadlessOverlay()
        ov.set_style(bg="RED", fg="#00FF00", font_size=99)
        self.assertEqual(ov.style, {"bg": "red", "fg": "#00ff00", "font_size": 48})
        self.assertEqual(ov.events[-1]["kind"], "overlay_style")
        with self.assertRaises(ValueError):
            ov.set_style(bg="not-a-color")

    def test_wayland_overlay_uses_notify_send(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            record = os.path.join(d, "record.txt")
            bin_dir = os.path.join(d, "bin")
            os.makedirs(bin_dir)
            script = os.path.join(bin_dir, "notify-send")
            with open(script, "w") as fh:
                fh.write("#!/usr/bin/env python3\n"
                         "import sys\n"
                         f"open({record!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n")
            os.chmod(script, 0o755)
            saved = (os.environ.get("PATH"), os.environ.get("WAYLAND_DISPLAY"))
            os.environ["PATH"] = bin_dir + os.pathsep + (saved[0] or "")
            os.environ["WAYLAND_DISPLAY"] = "wayland-test"
            try:
                ov = WaylandOverlay()
                ov.show_text("hello wayland")
                ov.annotate(10, 20, 5, "here")
                ov.set_style(bg="red", font_size=20)
            finally:
                if saved[0] is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = saved[0]
                if saved[1] is None:
                    os.environ.pop("WAYLAND_DISPLAY", None)
                else:
                    os.environ["WAYLAND_DISPLAY"] = saved[1]
            content = open(record).read()
            self.assertIn("hello wayland", content)
            self.assertIn("here (10, 20)", content)
            self.assertEqual(ov.style, {"bg": "red", "font_size": 20})
            self.assertTrue(all(e.get("delivered")
                                for e in ov.events
                                if e["kind"] in ("overlay_text", "annotate")))

    def test_wayland_overlay_requires_display(self):
        saved = os.environ.pop("WAYLAND_DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                WaylandOverlay()
        finally:
            if saved is not None:
                os.environ["WAYLAND_DISPLAY"] = saved

    def test_layer_shell_requires_real_socket_without_crashing(self):
        # gtk_init is fatal without a display: the socket pre-check must
        # turn a bogus WAYLAND_DISPLAY into BackendUnavailable instead.
        import tempfile
        saved = (os.environ.get("WAYLAND_DISPLAY"),
                 os.environ.get("XDG_RUNTIME_DIR"))
        with tempfile.TemporaryDirectory() as d:
            os.environ["WAYLAND_DISPLAY"] = "wayland-openskydive-nonexistent"
            os.environ["XDG_RUNTIME_DIR"] = d
            try:
                with self.assertRaises(BackendUnavailable):
                    LayerShellOverlay()
            finally:
                for key, val in zip(("WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"), saved):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val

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


class TestTkOverlayGeometry(unittest.TestCase):
    def test_screen_geometry_covers_full_display_at_origin(self):
        # F5 position parity: the Tk canvas must span the whole screen
        # at (0,0) so annotate(x, y) lands on the target element.
        from openskydive.overlay import screen_geometry
        self.assertEqual(screen_geometry(1920, 1080), "1920x1080+0+0")
        self.assertEqual(screen_geometry(800, 600), "800x600+0+0")


class TestLayerShellAnnotationGeometry(unittest.TestCase):
    def test_annotation_geometry_centers_circle_on_target(self):
        from openskydive.overlay import annotation_geometry
        ml, mt, w, h = annotation_geometry(300, 250, 40)
        self.assertEqual((ml, mt), (300 - 40 - 8, 250 - 40 - 8))
        self.assertEqual(w, 2 * 40 + 16)
        self.assertGreater(h, w)  # extra room for the label strip

    def test_annotation_geometry_clamps_at_screen_edge(self):
        from openskydive.overlay import annotation_geometry
        ml, mt, w, h = annotation_geometry(5, 5, 40)
        self.assertEqual((ml, mt), (0, 0))
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)

    def test_paint_annotations_draws_every_active_circle(self):
        from openskydive.overlay import _paint_annotations

        class FakeDraw:
            def __init__(self):
                self.circles = []

            def circle(self, cx, cy, r):
                self.circles.append((cx, cy, r))

            def text(self, s, x, y):
                pass

        fake = FakeDraw()
        _paint_annotations(fake, [(300, 250, 40, "one"), (700, 450, 30, "two")])
        self.assertEqual(fake.circles, [(300, 250, 40), (700, 450, 30)])

    def test_paint_annotation_draws_circle_and_label(self):
        from openskydive.overlay import _paint_annotation

        class FakeDraw:
            def __init__(self):
                self.calls = []

            def circle(self, cx, cy, r):
                self.calls.append(("circle", cx, cy, r))

            def text(self, s, x, y):
                self.calls.append(("text", s, x, y))

        fake = FakeDraw()
        _paint_annotation(fake, 48, 48, 40, "here")
        self.assertIn(("circle", 48, 48, 40), fake.calls)
        text_calls = [c for c in fake.calls if c[0] == "text"]
        self.assertEqual(len(text_calls), 1)
        self.assertEqual(text_calls[0][1], "here")
        # Label sits above the circle, horizontally centered on cx.
        self.assertLess(text_calls[0][3], 48 - 40)


class TestOvalRingRects(unittest.TestCase):
    def test_ring_rects_cover_ring_not_corners_or_center(self):
        # Glyph-perfect shaping (F5): rects must cover the oval stroke
        # ring, but NOT the bbox corners or the hollow center.
        from openskydive.overlay import _oval_ring_rects
        rects = _oval_ring_rects(160, 160, 240, 240, stroke_width=4)

        def inside(x, y):
            return any(rx <= x < rx + rw and ry <= y < ry + rh
                       for (rx, ry, rw, rh) in rects)

        # ring points (cardinal extremes + diagonal)
        self.assertTrue(inside(200, 161))
        self.assertTrue(inside(200, 239))
        self.assertTrue(inside(161, 200))
        self.assertTrue(inside(239, 200))
        # hollow center and bbox corners stay outside the shape
        self.assertFalse(inside(200, 200))
        self.assertFalse(inside(162, 162))
        self.assertFalse(inside(238, 162))
        # ring area is far smaller than the full bbox
        bbox_area = 80 * 80
        ring_area = sum(rw * rh for _, _, rw, rh in rects)
        self.assertLess(ring_area, bbox_area * 0.35)

    def test_ring_rects_degenerate_sizes(self):
        from openskydive.overlay import _oval_ring_rects
        self.assertEqual(_oval_ring_rects(0, 0, 0, 0), [])
        self.assertEqual(_oval_ring_rects(10, 10, 5, 5), [])


class TestCaptionLayout(unittest.TestCase):
    def test_caption_layout_skips_spaces_but_advances(self):
        # Per-glyph shaping (F5): caption text is laid out per
        # character; spaces advance the cursor but produce no item,
        # so the shaped region has transparent gaps between words.
        from openskydive.overlay import _caption_layout

        def measure(ch):
            return 6 if ch == " " else 10

        items = _caption_layout("AA BB", measure, x0=12)
        self.assertEqual(items, [("A", 12), ("A", 22), ("B", 38), ("B", 48)])

    def test_caption_layout_empty(self):
        from openskydive.overlay import _caption_layout
        self.assertEqual(_caption_layout("", lambda ch: 10), [])
        self.assertEqual(_caption_layout("   ", lambda ch: 10), [])


class TestGlyphInkRect(unittest.TestCase):
    def test_space_has_no_ink(self):
        from openskydive.overlay import _glyph_ink_rect
        self.assertIsNone(_glyph_ink_rect((10, 20, 18, 36), " ", 14, 2))

    def test_xheight_letter_trims_top_and_sides(self):
        from openskydive.overlay import _glyph_ink_rect
        # bbox height = ascent(14)+descent(3)=17, baseline at y=20+14=34
        r = _glyph_ink_rect((10, 20, 50, 37), "o", 14, 3)
        self.assertIsNotNone(r)
        x0, y0, x1, y1 = r
        self.assertGreater(y0, 20)        # top trimmed toward x-height
        self.assertGreater(x0, 10)        # side bearings trimmed
        self.assertLess(x1, 50)
        self.assertLessEqual(y1, 37)      # no descender

    def test_descender_letter_keeps_bottom(self):
        from openskydive.overlay import _glyph_ink_rect
        r = _glyph_ink_rect((10, 20, 20, 37), "g", 14, 3)
        self.assertIsNotNone(r)
        self.assertGreaterEqual(r[3], 36)  # reaches descender band

    def test_period_ink_is_small_and_low(self):
        from openskydive.overlay import _glyph_ink_rect
        r = _glyph_ink_rect((10, 20, 20, 37), ".", 14, 3)
        self.assertIsNotNone(r)
        height = r[3] - r[1]
        self.assertLessEqual(height, 5)
        self.assertGreaterEqual(r[3], 33)  # sits on the baseline

    def test_wide_letter_keeps_near_full_width(self):
        from openskydive.overlay import _glyph_ink_rect
        r = _glyph_ink_rect((10, 20, 30, 37), "W", 14, 3)
        self.assertIsNotNone(r)
        self.assertLessEqual(r[0] - 10, 2)
        self.assertGreaterEqual(r[2], 27)


class TestFreeTypeInkFractions(unittest.TestCase):
    def test_ink_rect_from_fractions(self):
        # Fractions (left/width of advance, top/height of ascent)
        # mapped onto a Tk cell bbox: pen at bb_x+1, baseline bb_y+ascent.
        from openskydive.overlay import _ink_rect_from_fractions
        bb = (99, 24, 120, 54)  # Tk cell for 'W' at size 13 (probed)
        fr = {"left": 0.0, "top": 0.52, "width": 1.0, "height": 0.52}
        r = _ink_rect_from_fractions(bb, fr, ascent=23, descent=7)
        self.assertIsNotNone(r)
        x0, y0, x1, y1 = r
        self.assertLessEqual(x0, 101)     # starts near pen position
        self.assertGreaterEqual(y0, 33)   # ink top ~12px above baseline 47
        self.assertLessEqual(y1, 49)      # ink bottom at baseline (+pad)
        self.assertGreaterEqual(x1, 115)  # wide glyph fills cell width

    def test_freetype_fractions_distinguish_glyphs(self):
        from openskydive.overlay import _ft_glyph_fractions
        fw = _ft_glyph_fractions("W")
        fi = _ft_glyph_fractions("i")
        if fw is None or fi is None:
            self.skipTest("libfreetype/font unavailable on this host")
        self.assertGreater(fw["width"], 0.9)
        self.assertLess(fi["width"], 0.75)
        self.assertGreater(fi["left"], 0.0)


class TestCharCells(unittest.TestCase):
    def test_char_cells_split_bbox_by_measure_widths(self):
        # Multi-char label shaping: item bbox (pen-1 .. pen+total+1)
        # splits into per-char cells; spaces advance but yield none.
        from openskydive.overlay import _char_cells
        cells = _char_cells((99, 24, 130, 54), "a b", [10, 6, 12])
        self.assertEqual(cells, [("a", (100, 24, 110, 54)),
                                 ("b", (116, 24, 128, 54))])


class TestGlyphOutlineRects(unittest.TestCase):
    def test_row_intervals_map_to_scaled_rects_and_merge(self):
        from openskydive.overlay import _row_intervals_to_rects
        # intervals: (top_frac_of_ascent, x0_frac, x1_frac, height_frac)
        intervals = [(0.50, 0.10, 0.50, 0.10),
                     (0.40, 0.10, 0.50, 0.10),   # contiguous, same x -> merged
                     (0.40, 0.70, 0.90, 0.10)]
        rects = _row_intervals_to_rects(intervals, pen_x=100, baseline=47,
                                        cell_w=20, ascent=23)
        # merged bar: x 102..110, y baseline-0.5*23=35.5 .. +0.2*23 -> 40.1
        self.assertTrue(any(r[0] <= 102 and r[0] + r[2] >= 110 and r[1] <= 36
                            and r[1] + r[3] >= 40 for r in rects), rects)
        self.assertTrue(any(r[0] >= 113 for r in rects), rects)

    def test_freetype_outline_intervals_for_o_and_space(self):
        from openskydive.overlay import _ft_glyph_row_intervals
        io_ = _ft_glyph_row_intervals("o")
        if io_ is None:
            self.skipTest("libfreetype/font unavailable on this host")
        self.assertTrue(io_)
        self.assertEqual(_ft_glyph_row_intervals(" "), [])


class TestDialogDetection(unittest.TestCase):
    def _frame(self, w=100, h=80, center=False):
        from openskydive.frames import Frame
        px = bytearray(w * h * 3)
        if center:
            for y in range(h // 4, 3 * h // 4):
                for x in range(w // 4, 3 * w // 4):
                    i = (y * w + x) * 3
                    px[i:i + 3] = b"\xff\xff\xff"
        return Frame(seq=0, timestamp=0.0, width=w, height=h,
                     source="test", pixels=bytes(px))

    def test_center_diff_detects_dialog(self):
        from openskydive.dialogs import center_diff_ratio, dialog_appeared
        a = self._frame()
        b = self._frame(center=True)
        self.assertGreater(center_diff_ratio(a, b), 0.2)
        self.assertTrue(dialog_appeared(a, b))

    def test_identical_frames_no_dialog(self):
        from openskydive.dialogs import center_diff_ratio, dialog_appeared
        a = self._frame(center=True)
        self.assertEqual(center_diff_ratio(a, a), 0.0)
        self.assertFalse(dialog_appeared(a, a))

    def test_corner_only_change_is_not_dialog(self):
        from openskydive.frames import Frame
        from openskydive.dialogs import dialog_appeared
        w, h = 100, 80
        px = bytearray(w * h * 3)
        for y in range(0, 10):
            for x in range(0, 10):
                i = (y * w + x) * 3
                px[i:i + 3] = b"\xff\xff\xff"
        a = Frame(0, 0.0, w, h, "test", pixels=bytes(w * h * 3))
        b = Frame(0, 0.0, w, h, "test", pixels=bytes(px))
        self.assertFalse(dialog_appeared(a, b))


class TestConfirmSaveDialog(unittest.TestCase):
    def _frame(self, dialog=False):
        from openskydive.frames import Frame
        w, h = 200, 160
        px = bytearray(w * h * 3)
        if dialog:
            for y in range(h // 4, 3 * h // 4):
                for x in range(w // 4, 3 * w // 4):
                    i = (y * w + x) * 3
                    px[i:i + 3] = b"\xff\xff\xff"
        return Frame(0, 0.0, w, h, "test", pixels=bytes(px))

    def test_confirm_via_mnemonic_when_dialog_disappears(self):
        from openskydive.dialogs import confirm_save_dialog
        from openskydive.actions import Action
        state = {"dialog": True, "file": False}
        acts = []

        def grab():
            return self._frame(dialog=state["dialog"])

        def act(action):
            acts.append(action)
            if action.kind == "key" and action.args.get("keys") == ["alt", "s"]:
                state["dialog"] = False
                state["file"] = True

        before = self._frame()
        result = confirm_save_dialog(grab, act, before,
                                     file_exists=lambda: state["file"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["via"], "mnemonic-alt+s")

    def test_confirm_escalates_to_button_click(self):
        from openskydive.dialogs import confirm_save_dialog
        state = {"dialog": True, "file": False}
        clicks = []

        def grab():
            return self._frame(dialog=state["dialog"])

        def click(x, y):
            clicks.append((x, y))
            state.update(dialog=False, file=True)

        result = confirm_save_dialog(grab, lambda a: None, self._frame(),
                                     file_exists=lambda: state["file"],
                                     click=click)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["via"], "save-button-click")
        self.assertTrue(clicks)


class TestOpenSaveDialog(unittest.TestCase):
    def _frame(self, dialog=False):
        from openskydive.frames import Frame
        w, h = 200, 160
        px = bytearray(w * h * 3)
        if dialog:
            for y in range(h // 4, 3 * h // 4):
                for x in range(w // 4, 3 * w // 4):
                    i = (y * w + x) * 3
                    px[i:i + 3] = b"\xff\xff\xff"
        return Frame(0, 0.0, w, h, "test", pixels=bytes(px))

    def test_ctrl_s_opens_dialog_directly(self):
        from openskydive.dialogs import open_save_dialog
        state = {"dialog": False}
        clicks = []

        def grab():
            return self._frame(state["dialog"])

        def act(action):
            if action.args.get("keys") == ["ctrl", "s"]:
                state["dialog"] = True

        result = open_save_dialog(grab, act, self._frame(),
                                  click=lambda x, y: clicks.append((x, y)),
                                  sleep=lambda s: None)
        self.assertTrue(result["opened"])
        self.assertEqual(result["via"], "ctrl+s")
        self.assertEqual(clicks, [])

    def test_file_menu_fallback_when_ctrl_s_fails(self):
        # Live finding: xdotool ctrl+s sometimes never opens the
        # dialog (focus-state dependent); File > Save menu click is
        # the verified fallback, re-checked by center-diff.
        from openskydive.dialogs import open_save_dialog
        state = {"dialog": False, "menu": False}
        clicks = []

        def grab():
            return self._frame(state["dialog"])

        def click(x, y):
            clicks.append((x, y))
            if state["menu"]:
                state["dialog"] = True
            elif (x, y) == (2, 6):
                state["menu"] = True

        result = open_save_dialog(grab, lambda a: None, self._frame(),
                                  click=click, sleep=lambda s: None)
        self.assertTrue(result["opened"])
        self.assertEqual(result["via"], "file-menu")
        self.assertEqual(clicks[0], (2, 6))   # File menu fraction of 200x160
        self.assertEqual(clicks[1], (4, 52))  # Save item fraction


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

    def _fake_hex_env(self, tmp, hex_body, with_arecord=True):
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        hex_path = bin_dir / "hex"
        self._write_shim(hex_path, hex_body)
        if with_arecord:
            self._write_shim(bin_dir / "arecord", """
import json, os, pathlib, sys
args = sys.argv[1:]
pathlib.Path(os.environ["FAKE_ARGS_FILE"]).write_text(json.dumps(args))
pathlib.Path(args[-1]).write_bytes(b"RIFF-ish-audio")
""")
        models = tmp / "models"
        models.mkdir()
        (models / "parakeet-unified-en-0.6b-Q8_0.gguf").write_bytes(b"gguf")
        env = {
            "PATH": str(bin_dir),
            "HEX_MODELS_DIR": str(models),
        }
        remove = ("OPENSKYDIVE_STT_CMD", "OPENSKYDIVE_RECORD_CMD",
                  "HEX_BIN", "HEX_STT_MODEL", "OPENSKYDIVE_GUI_STT")
        return env, remove

    @staticmethod
    def _write_shim(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    @contextlib.contextmanager
    def _patched_env(self, updates, remove=()):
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

    def test_auto_resolves_hex_parakeet_with_arecord_and_deletes_wav(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            hex_args = tmp / "hex-args.json"
            hex_info = tmp / "hex-info.json"
            arecord_args = tmp / "arecord-args.json"
            hex_body = f"""
import json, pathlib, os, sys
args = sys.argv[1:]
pathlib.Path({str(hex_args)!r}).write_text(json.dumps(args))
audio = pathlib.Path(args[-1])
pathlib.Path({str(hex_info)!r}).write_text(json.dumps(
    {{"exists": audio.exists(), "size": audio.stat().st_size}}))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": " open the browser "}}))
"""
            env, remove = self._fake_hex_env(tmp, hex_body)
            env["FAKE_ARGS_FILE"] = str(arecord_args)
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
                self.assertIsInstance(inp, MicSpeechInput)
                self.assertIn("Hex", note)
                self.assertIn("Parakeet Unified English", note)
                self.assertIn("hex transcribe", note)
                text = inp.transcribe()
            self.assertEqual(text, "open the browser")
            self.assertIn("audio deleted after transcription", note)
            self.assertIsNotNone(inp.last_audio_path)
            self.assertFalse(os.path.exists(inp.last_audio_path))
            self.assertEqual(
                json.loads(hex_args.read_text()),
                ["transcribe", "--json", "--", inp.last_audio_path])
            self.assertEqual(
                json.loads(arecord_args.read_text()),
                ["-f", "cd", "-t", "wav", inp.last_audio_path])
            self.assertEqual(json.loads(hex_info.read_text()),
                             {"exists": True, "size": 14})

    def test_explicit_stt_cmd_keeps_precedence_over_hex(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            hex_marker = tmp / "hex-called"
            hex_body = f"""
import pathlib
pathlib.Path({str(hex_marker)!r}).write_text("called")
print('{{"version": 6, "status": "transcript", "text": "wrong"}}')
"""
            env, remove = self._fake_hex_env(tmp, hex_body)
            env["FAKE_ARGS_FILE"] = str(tmp / "arecord-args.json")
            env["OPENSKYDIVE_STT_CMD"] = (
                f'{sys.executable} -c "print(\'heard explicit\')" {{audio}}')
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
                self.assertIsInstance(inp, MicSpeechInput)
                self.assertIn("mic speech input", note)
                self.assertNotIn("Hex", note)
                self.assertNotIn("Parakeet", note)
                text = inp.transcribe()
            self.assertEqual(text, "heard explicit")
            self.assertFalse(hex_marker.exists())
            self.assertFalse(os.path.exists(inp.last_audio_path))

    def test_hex_auto_uses_record_cmd_when_arecord_missing(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            hex_args = tmp / "hex-args.json"
            hex_body = f"""
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(hex_args)!r}).write_text(json.dumps(args))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": "via record cmd"}}))
"""
            env, remove = self._fake_hex_env(tmp, hex_body,
                                             with_arecord=False)
            env["OPENSKYDIVE_RECORD_CMD"] = (
                f'{sys.executable} -c "import sys;'
                f"open(sys.argv[1],'wb').write(b'wav-bytes')\" {{out}}")
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
                self.assertIsInstance(inp, MicSpeechInput)
                self.assertIn("Parakeet Unified English", note)
                self.assertEqual(inp.transcribe(), "via record cmd")
            self.assertFalse(os.path.exists(inp.last_audio_path))
            self.assertEqual(json.loads(hex_args.read_text())[-1],
                             inp.last_audio_path)

    def test_invalid_record_cmd_falls_back_to_arecord_with_warning(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            arecord_args = tmp / "arecord-args.json"
            hex_body = """
import json
print(json.dumps({"version": 6, "status": "transcript",
                  "text": "fallback recorder"}))
"""
            env, remove = self._fake_hex_env(tmp, hex_body, with_arecord=True)
            env["FAKE_ARGS_FILE"] = str(arecord_args)
            env["OPENSKYDIVE_RECORD_CMD"] = '"unterminated'
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
                self.assertIsInstance(inp, MicSpeechInput)
                self.assertIn("mic speech input", note)
                self.assertIn("invalid OPENSKYDIVE_RECORD_CMD", note)
                self.assertIn("falling back to arecord", note)
                self.assertEqual(inp.transcribe(), "fallback recorder")
            self.assertEqual(
                json.loads(arecord_args.read_text()),
                ["-f", "cd", "-t", "wav", inp.last_audio_path])
            self.assertFalse(os.path.exists(inp.last_audio_path))

    def test_invalid_record_cmd_without_arecord_is_clear_notice(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env, remove = self._fake_hex_env(tmp, "pass\n",
                                             with_arecord=False)
            for bad in ('"unterminated', '""', "   "):
                env["OPENSKYDIVE_RECORD_CMD"] = bad
                with self._patched_env(env, remove):
                    inp, note = resolve_speech_input()
                self.assertIsInstance(inp, NullSpeechInput)
                self.assertIn("speech input unavailable", note)
                self.assertIn("invalid OPENSKYDIVE_RECORD_CMD", note)
            env["OPENSKYDIVE_RECORD_CMD"] = '"unterminated'
            env["OPENSKYDIVE_STT_CMD"] = (
                f'{sys.executable} -c "print(\'heard\')" {{audio}}')
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
            self.assertIsInstance(inp, NullSpeechInput)
            self.assertIn("invalid OPENSKYDIVE_RECORD_CMD", note)

    def test_no_recorder_or_no_hex_keeps_unavailable_notice(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env, remove = self._fake_hex_env(tmp, "pass\n",
                                             with_arecord=False)
            with self._patched_env(env, remove):
                inp, note = resolve_speech_input()
            self.assertIsInstance(inp, NullSpeechInput)
            self.assertIn("speech input unavailable", note)
            self.assertIn("OPENSKYDIVE_STT_CMD", note)
            empty_bin = tmp / "empty-bin"
            empty_bin.mkdir()
            env2 = {"PATH": str(empty_bin),
                    "HEX_MODELS_DIR": str(tmp / "models")}
            with self._patched_env(env2, remove):
                inp, note = resolve_speech_input()
            self.assertIsInstance(inp, NullSpeechInput)
            self.assertIn("speech input unavailable", note)
            self.assertIn("OPENSKYDIVE_STT_CMD", note)


class TestSpeechInputStreamPrecedence(unittest.TestCase):
    def test_record_stream_cmd_is_documented_not_used_for_wav_capture(self):
        import sys
        saved = {k: os.environ.get(k) for k in (
            "OPENSKYDIVE_STT_CMD", "OPENSKYDIVE_RECORD_CMD",
            "OPENSKYDIVE_RECORD_STREAM_CMD")}
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            stt = tmp / "stt.py"
            stt.write_text(
                "import sys\n"
                "print('open:' + open(sys.argv[1], 'rb').read().decode())\n")
            rec = tmp / "rec.py"
            rec.write_text(
                "import sys\n"
                "open(sys.argv[1], 'wb').write(b'wavdata')\n")
            os.environ["OPENSKYDIVE_STT_CMD"] = (
                f'"{sys.executable}" "{stt}" {{audio}}')
            os.environ["OPENSKYDIVE_RECORD_CMD"] = (
                f'"{sys.executable}" "{rec}" {{out}}')
            os.environ["OPENSKYDIVE_RECORD_STREAM_CMD"] = "cat /dev/zero"
            try:
                inp, note = resolve_speech_input()
                self.assertIsInstance(inp, MicSpeechInput)
                self.assertIn("OPENSKYDIVE_RECORD_STREAM_CMD is streaming-only",
                              note)
                self.assertIn("audio deleted after transcription", note)
                self.assertEqual(inp.transcribe(), "open:wavdata")
                self.assertIsNotNone(inp.last_audio_path)
                self.assertFalse(os.path.exists(inp.last_audio_path))
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
