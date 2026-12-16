"""On-screen overlay (Skydive parity F5/F6/F7): annotations, on-screen
text, and a stop button — drawn over the desktop where a display allows,
recorded as events headless."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time

from .frames import BackendUnavailable

_COLOR_NAMES = {"black", "white", "red", "green", "blue", "yellow",
               "purple", "orange", "pink", "cyan", "magenta", "gray", "grey"}


def _validate_color(value) -> str:
    if not isinstance(value, str):
        raise ValueError(f"unsupported colour: {value!r}")
    v = value.strip().lower()
    if v in _COLOR_NAMES or re.fullmatch(r"#[0-9a-f]{6}", v):
        return v
    raise ValueError(
        f"unsupported colour: {value!r} (use a colour name or #rrggbb)")


def _validate_font_size(value) -> int:
    return max(8, min(48, int(value)))


CAPTION_TAG = "caption"
ANNOTATE_TAG = "annotate"
LISTEN_TAG = "listening"


def stop_button_default_pos(screen_w: int, screen_h: int) -> tuple[int, int]:
    """Default on-screen Stop button position: top-center, just below
    the floating status widget (y=14..~50). Kept away from the
    bottom dock/taskbar corner where it hid buttons (user-reported)."""
    return max(0, int(screen_w) // 2), 56


def screen_geometry(width: int, height: int) -> str:
    """Tk window geometry covering the whole display at (0, 0) (F5):
    annotate(x, y) then lands on the actual screen coordinates."""
    return f"{int(width)}x{int(height)}+0+0"


ANNOTATION_PAD = 8
ANNOTATION_LABEL_H = 18


def annotation_geometry(x: int, y: int, radius: int,
                        pad: int = ANNOTATION_PAD,
                        label_h: int = ANNOTATION_LABEL_H
                        ) -> tuple[int, int, int, int]:
    """Layer-shell margins + size for a positioned annotation window
    (F5): the window sits so its circle is centered on (x, y); margins
    clamp at the screen edge. Returns (margin_left, margin_top,
    width, height) — height includes a label strip below the circle."""
    r = max(1, int(radius))
    ml = max(0, int(x) - r - pad)
    mt = max(0, int(y) - r - pad)
    return ml, mt, 2 * r + 2 * pad, 2 * r + 2 * pad + label_h


def _paint_annotation(draw, cx: float, cy: float, r: float,
                      label: str = "") -> None:
    """Draw one annotation through a `draw` adapter (circle + optional
    label above it). The cairo adapter is _CairoDraw; unit tests use a
    recording fake with the same two methods."""
    draw.circle(cx, cy, r)
    if label:
        draw.text(label, cx, cy - r - 6)


def _paint_annotations(draw, annotations) -> None:
    """Paint every active annotation (x, y, r, label) in absolute
    surface coordinates — the fullscreen multi-annotation surface."""
    for (x, y, r, label) in annotations:
        _paint_annotation(draw, x, y, r, label)


class _CairoDraw:
    """ctypes cairo adapter for GtkDrawingArea draw callbacks."""

    def __init__(self, cairo_lib, cr):
        self._cairo = cairo_lib
        self._cr = cr
        # ctypes cannot convert bare Python floats without argtypes.
        import ctypes
        dp = ctypes.c_double
        vp = ctypes.c_void_p
        cairo_lib.cairo_set_source_rgba.argtypes = [vp, dp, dp, dp, dp]
        cairo_lib.cairo_set_line_width.argtypes = [vp, dp]
        cairo_lib.cairo_arc.argtypes = [vp, dp, dp, dp, dp, dp]
        cairo_lib.cairo_stroke.argtypes = [vp]
        cairo_lib.cairo_set_font_size.argtypes = [vp, dp]
        cairo_lib.cairo_move_to.argtypes = [vp, dp, dp]
        cairo_lib.cairo_show_text.argtypes = [vp, ctypes.c_char_p]

    def circle(self, cx, cy, r):
        c = self._cairo
        c.cairo_set_source_rgba(self._cr, 0.98, 0.80, 0.08, 1.0)
        c.cairo_set_line_width(self._cr, 3.0)
        c.cairo_arc(self._cr, float(cx), float(cy), float(r), 0.0, 6.283185307179586)
        c.cairo_stroke(self._cr)

    def text(self, s, x, y):
        c = self._cairo
        c.cairo_set_source_rgba(self._cr, 0.98, 0.80, 0.08, 1.0)
        c.cairo_set_font_size(self._cr, 13.0)
        c.cairo_move_to(self._cr, float(x), float(y))
        c.cairo_show_text(self._cr, str(s).encode())


def _load_gtk_lib(ctypes_mod, soname: str):
    """Load a GTK-adjacent library by runtime soname, falling back to
    the unversioned name; returns None when unavailable."""
    for name in (soname, soname.rsplit(".so.", 1)[0] + ".so"):
        try:
            return ctypes_mod.CDLL(name)
        except OSError:
            continue
    return None


def _caption_layout(text: str, measure, x0: int = 12
                    ) -> list[tuple[str, int]]:
    """Per-glyph caption layout (F5): returns (char, x) for every
    non-whitespace character; whitespace advances the cursor (via
    `measure`) but produces no item, leaving transparent gaps in the
    XShape region between words."""
    items = []
    x = x0
    for ch in text:
        w = measure(ch)
        if ch.strip():
            items.append((ch, x))
        x += w
    return items


def _char_cells(bb, text: str, widths) -> list[tuple[str, tuple]]:
    """Split a multi-char text item bbox into per-char cells:
    pen starts at bb_x+1 (probed Tk geometry), each char advances by
    its measured width; whitespace yields no cell."""
    pen = bb[0] + 1
    cells = []
    for ch, w in zip(text, widths):
        if ch.strip():
            cells.append((ch, (pen, bb[1], pen + w, bb[3])))
        pen += w
    return cells


def _glyph_ink_rect(bb, ch: str, ascent: int, descent: int, pad: int = 1):
    """Approximate ink rectangle for one glyph inside its Tk cell bbox
    (F5 glyph shaping): whitespace -> None; horizontal trim by char
    class ink fraction (centered, padded, clamped to the bbox);
    vertical band by class (x-height, cap/tall, descender, low
    punctuation, top accents). Heuristic by design — conservative
    fractions + pad avoid clipping ink; multi-char text falls back
    to the whole bbox at the call site."""
    if not ch or not ch.strip():
        return None
    x1, y1, x2, y2 = bb
    if x2 <= x1 or y2 <= y1:
        return None
    baseline = y1 + ascent
    if ch in "iljI.,:;|'!":
        frac = 0.45
    elif ch in "WM@%":
        frac = 0.95
    elif ch in "ftr":
        frac = 0.75
    else:
        frac = 0.82
    w = x2 - x1
    ink_w = w * frac
    ix0 = x1 + (w - ink_w) / 2.0
    ix1 = ix0 + ink_w
    if ch in "gjpqy,":
        iy0, iy1 = baseline - 0.59 * ascent, y2
    elif ch in ".,:;":
        iy0, iy1 = baseline - 0.12 * ascent, baseline + 0.02 * ascent
    elif ch in "'`\"^~":
        iy0, iy1 = y1, baseline - 0.45 * ascent
    elif ch in "aceimnorsuvwxz":
        iy0, iy1 = baseline - 0.59 * ascent, baseline
    elif ch.isupper() or ch.isdigit() or ch in "bdfhklt":
        iy0, iy1 = baseline - 0.72 * ascent, baseline
    else:
        iy0, iy1 = y1, y2
    import math
    rx0 = max(x1, int(math.floor(ix0)) - pad)
    rx1 = min(x2, int(math.ceil(ix1)) + pad)
    ry0 = max(y1, int(math.floor(iy0)) - pad)
    ry1 = min(y2, int(math.ceil(iy1)) + pad)
    if rx1 <= rx0 or ry1 <= ry0:
        return None
    return (rx0, ry0, rx1, ry1)


_FT_CACHE: dict = {}


def _ft_context():
    """Lazy FreeType context (lib + face at 100px) or None. Struct
    layouts verified against the system freetype.h (FT_Short fields
    in FT_FaceRec — FT_Long there was the earlier probe's bug)."""
    if "ctx" in _FT_CACHE:
        return _FT_CACHE["ctx"]
    ctx = None
    try:
        import ctypes
        ft = None
        for name in ("libfreetype.so.6", "libfreetype.so"):
            try:
                ft = ctypes.CDLL(name)
                break
            except OSError:
                continue
        if ft is None:
            raise OSError("libfreetype unavailable")

        class FTVector(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class FTGeneric(ctypes.Structure):
            _fields_ = [("data", ctypes.c_void_p),
                        ("finalizer", ctypes.c_void_p)]

        class FTBBox(ctypes.Structure):
            _fields_ = [(n, ctypes.c_long)
                        for n in ("xMin", "yMin", "xMax", "yMax")]

        class FTGlyphMetrics(ctypes.Structure):
            _fields_ = [(n, ctypes.c_long) for n in (
                "width", "height", "horiBearingX", "horiBearingY",
                "horiAdvance", "vertBearingX", "vertBearingY",
                "vertAdvance")]

        class FTBitmap(ctypes.Structure):
            _fields_ = [("rows", ctypes.c_uint), ("width", ctypes.c_uint),
                        ("pitch", ctypes.c_int),
                        ("buffer", ctypes.POINTER(ctypes.c_ubyte)),
                        ("num_grays", ctypes.c_ushort),
                        ("pixel_mode", ctypes.c_ubyte),
                        ("palette_mode", ctypes.c_ubyte),
                        ("palette", ctypes.c_void_p)]

        class FTGlyphSlotRec(ctypes.Structure):
            _fields_ = [("library", ctypes.c_void_p), ("face", ctypes.c_void_p),
                        ("next", ctypes.c_void_p),
                        ("glyph_index", ctypes.c_uint),
                        ("generic", FTGeneric), ("metrics", FTGlyphMetrics),
                        ("linearHoriAdvance", ctypes.c_long),
                        ("linearVertAdvance", ctypes.c_long),
                        ("advance", FTVector), ("format", ctypes.c_uint),
                        ("bitmap", FTBitmap), ("bitmap_left", ctypes.c_int),
                        ("bitmap_top", ctypes.c_int)]

        class FTFaceRec(ctypes.Structure):
            _fields_ = [("num_faces", ctypes.c_long),
                        ("face_index", ctypes.c_long),
                        ("face_flags", ctypes.c_long),
                        ("style_flags", ctypes.c_long),
                        ("num_glyphs", ctypes.c_long),
                        ("family_name", ctypes.c_char_p),
                        ("style_name", ctypes.c_char_p),
                        ("num_fixed_sizes", ctypes.c_int),
                        ("available_sizes", ctypes.c_void_p),
                        ("num_charmaps", ctypes.c_int),
                        ("charmaps", ctypes.c_void_p),
                        ("generic", FTGeneric), ("bbox", FTBBox),
                        ("units_per_EM", ctypes.c_ushort),
                        ("ascender", ctypes.c_short),
                        ("descender", ctypes.c_short),
                        ("height", ctypes.c_short),
                        ("max_advance_width", ctypes.c_short),
                        ("max_advance_height", ctypes.c_short),
                        ("underline_position", ctypes.c_short),
                        ("underline_thickness", ctypes.c_short),
                        ("glyph", ctypes.POINTER(FTGlyphSlotRec)),
                        ("size", ctypes.c_void_p), ("charmap", ctypes.c_void_p)]

        lib = ctypes.c_void_p()
        ft.FT_Init_FreeType.restype = ctypes.c_int
        ft.FT_Init_FreeType.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        if ft.FT_Init_FreeType(ctypes.byref(lib)) != 0:
            raise OSError("FT_Init_FreeType failed")
        ft.FT_New_Face.restype = ctypes.c_int
        ft.FT_New_Face.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                   ctypes.c_long,
                                   ctypes.POINTER(ctypes.c_void_p)]
        face = ctypes.c_void_p()
        font_path = None
        for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                     "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                     "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                     "/usr/share/fonts/TTF/DejaVuSans.ttf"):
            if os.path.exists(cand):
                font_path = cand
                break
        if font_path is None or ft.FT_New_Face(
                lib, font_path.encode(), 0, ctypes.byref(face)) != 0:
            raise OSError("no usable font face")
        ft.FT_Set_Pixel_Sizes.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                          ctypes.c_uint]
        if ft.FT_Set_Pixel_Sizes(face, 0, 100) != 0:
            raise OSError("FT_Set_Pixel_Sizes failed")
        ft.FT_Load_Char.restype = ctypes.c_int
        ft.FT_Load_Char.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                    ctypes.c_int32]
        ctx = (ft, face, FTFaceRec, ctypes)
    except Exception:
        ctx = None
    _FT_CACHE["ctx"] = ctx
    return ctx


def _ft_glyph_fractions(ch: str):
    """True ink fractions for one glyph from FreeType bitmap metrics:
    left/width as fractions of advance, top/height as fractions of
    the font ascender (at 100px). None when FreeType/a font is
    unavailable or the glyph has no ink (e.g. space)."""
    ctx = _ft_context()
    if ctx is None or not ch:
        return None
    ft, face, FTFaceRec, ctypes = ctx
    try:
        if ft.FT_Load_Char(face, ord(ch), 0) != 0:
            return None
        frec = ctypes.cast(face, ctypes.POINTER(FTFaceRec)).contents
        slot = frec.glyph.contents
        adv = slot.metrics.horiAdvance / 64.0
        if adv <= 0 or slot.bitmap.width == 0 or slot.bitmap.rows == 0:
            return None
        ascent_px = frec.ascender * 100.0 / frec.units_per_EM
        if ascent_px <= 0:
            return None
        return {"left": slot.bitmap_left / adv,
                "width": slot.bitmap.width / adv,
                "top": slot.bitmap_top / ascent_px,
                "height": slot.bitmap.rows / ascent_px}
    except Exception:
        return None


_FT_OUTLINE_CACHE: dict = {}


def _ft_glyph_row_intervals(ch: str):
    """True glyph outline as horizontal ink intervals per bitmap row,
    from a FreeType-rendered glyph: list of
    (top_frac_of_ascent, x0_frac_of_advance, x1_frac, height_frac),
    topmost row first. [] for inkless glyphs (space), None when
    FreeType/a font is unavailable."""
    if ch in _FT_OUTLINE_CACHE:
        return _FT_OUTLINE_CACHE[ch]
    result = None
    ctx = _ft_context()
    if ctx is not None and ch:
        ft, face, FTFaceRec, ctypes = ctx
        try:
            if ft.FT_Load_Char(face, ord(ch), 0) == 0:
                frec = ctypes.cast(face, ctypes.POINTER(FTFaceRec)).contents
                ft.FT_Render_Glyph.argtypes = [ctypes.c_void_p, ctypes.c_int]
                ft.FT_Render_Glyph.restype = ctypes.c_int
                if ft.FT_Render_Glyph(frec.glyph, 0) == 0:
                    slot = frec.glyph.contents
                    bmp = slot.bitmap
                    adv = slot.metrics.horiAdvance / 64.0
                    ascent_px = frec.ascender * 100.0 / frec.units_per_EM
                    intervals = []
                    if adv > 0 and ascent_px > 0 and bmp.width and bmp.rows:
                        stride = abs(bmp.pitch)
                        for r in range(bmp.rows):
                            base = ((bmp.rows - 1 - r) * stride
                                    if bmp.pitch < 0 else r * stride)
                            top_frac = (slot.bitmap_top - r) / ascent_px
                            x = 0
                            while x < bmp.width:
                                if bmp.buffer[base + x] == 0:
                                    x += 1
                                    continue
                                x0 = x
                                while x < bmp.width and bmp.buffer[base + x]:
                                    x += 1
                                intervals.append((top_frac, x0 / adv,
                                                  x / adv, 1.0 / ascent_px))
                    result = intervals
        except Exception:
            result = None
    _FT_OUTLINE_CACHE[ch] = result
    return result


def _row_intervals_to_rects(intervals, pen_x: float, baseline: float,
                            cell_w: float, ascent: float, pad: int = 1
                            ) -> list[tuple[int, int, int, int]]:
    """Map outline row intervals onto a Tk cell and merge vertically
    contiguous rows with identical x-ranges into single rects."""
    if not intervals:
        return []
    import math
    # topmost first (largest top fraction), rounded fraction keys;
    # merged entries are (top, x0, x1, bottom) in fraction space.
    runs = sorted(intervals, key=lambda t: (-t[0], t[1]))
    merged = []
    for (top, fx0, fx1, h) in runs:
        fx0, fx1 = round(fx0, 4), round(fx1, 4)
        if (merged and merged[-1][1] == fx0 and merged[-1][2] == fx1
                and abs(merged[-1][3] - top) < 1e-6):
            t0, x0, x1, _b = merged[-1]
            merged[-1] = (t0, x0, x1, top - h)
        else:
            merged.append((top, fx0, fx1, top - h))
    rects = []
    for (top, fx0, fx1, bottom) in merged:
        rx0 = int(math.floor(pen_x + fx0 * cell_w)) - pad
        rx1 = int(math.ceil(pen_x + fx1 * cell_w)) + pad
        ry0 = int(math.floor(baseline - top * ascent)) - pad
        ry1 = int(math.ceil(baseline - bottom * ascent)) + pad
        if rx1 > rx0 and ry1 > ry0:
            rects.append((rx0, ry0, rx1 - rx0, ry1 - ry0))
    return rects


def _ink_rects_for_char(cell_bb, ch, pen_x, cell_w, ascent, descent):
    """Best ink rects for one glyph cell: true outline intervals if
    available, else FreeType fractions, else Tk-metrics heuristic."""
    intervals = _ft_glyph_row_intervals(ch)
    if intervals:
        baseline = cell_bb[1] + ascent
        return _row_intervals_to_rects(intervals, pen_x, baseline,
                                       cell_w, ascent)
    fr = _ft_glyph_fractions(ch)
    if fr:
        ink = _ink_rect_from_fractions(cell_bb, fr, ascent, descent)
        if ink:
            return [(ink[0], ink[1], ink[2] - ink[0], ink[3] - ink[1])]
        return []
    ink = _glyph_ink_rect(cell_bb, ch, ascent, descent)
    return [(ink[0], ink[1], ink[2] - ink[0], ink[3] - ink[1])] if ink else []


def _ink_rect_from_fractions(bb, fr, ascent: int, descent: int, pad: int = 1):
    """Map FreeType ink fractions onto a Tk cell bbox (probed:
    bbox = [pen-1, pen+advance+1] x [top, top+ascent+descent])."""
    import math
    if not fr:
        return None
    x1, y1, x2, y2 = bb
    pen_x = x1 + 1
    cell_w = max(1, (x2 - x1) - 2)
    baseline = y1 + ascent
    ix0 = pen_x + fr["left"] * cell_w
    ix1 = ix0 + fr["width"] * cell_w
    iy0 = baseline - fr["top"] * ascent
    iy1 = iy0 + fr["height"] * ascent
    rx0 = max(x1 - 2, int(math.floor(ix0)) - pad)
    rx1 = min(x2 + 2, int(math.ceil(ix1)) + pad)
    ry0 = max(y1 - 2, int(math.floor(iy0)) - pad)
    ry1 = min(y2 + 2, int(math.ceil(iy1)) + pad)
    if rx1 <= rx0 or ry1 <= ry0:
        return None
    return (rx0, ry0, rx1, ry1)


def _oval_ring_rects(x1, y1, x2, y2, stroke_width: float = 4.0
                     ) -> list[tuple[int, int, int, int]]:
    """Glyph-perfect (per-row) rectangles covering an oval's stroke
    ring, NOT its bounding box: corners and hollow center excluded.
    Used for XShape shaping so desktop shows through the ring hole."""
    import math
    if x2 <= x1 or y2 <= y1:
        return []
    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    rx = (x2 - x1) / 2.0
    ry = (y2 - y1) / 2.0
    half = max(0.5, float(stroke_width) / 2.0)
    orx, ory = rx + half, ry + half
    irx, iry = max(rx - half, 0.0), max(ry - half, 0.0)
    rects = []
    for yy in range(int(math.floor(y1 - half)), int(math.ceil(y2 + half)) + 1):
        def _dx(rad_x, rad_y):
            if rad_y <= 0 or rad_x <= 0:
                return 0.0
            t = (yy - cy) / rad_y
            if abs(t) > 1:
                return None
            return rad_x * math.sqrt(max(0.0, 1.0 - t * t))

        dxo = _dx(orx, ory)
        if dxo is None:
            continue
        dxi = _dx(irx, iry) or 0.0
        for lo, hi in ((cx - dxo, cx - dxi), (cx + dxi, cx + dxo)):
            x_lo, x_hi = int(math.floor(lo)), int(math.ceil(hi))
            if x_hi > x_lo:
                rects.append((x_lo, yy, x_hi - x_lo, 1))
    return rects


_XRECT_CACHE = None


def _xrectangle_type():
    """ctypes XRectangle for XShapeCombineRectangles (lazily built so
    headless imports never require the X11 libraries). Cached: the
    argtypes installed at connection setup must accept arrays of this
    exact class (a fresh class per call raises ArgumentError)."""
    global _XRECT_CACHE
    if _XRECT_CACHE is None:
        import ctypes

        class _XRectangle(ctypes.Structure):
            _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                        ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]

        _XRECT_CACHE = _XRectangle
    return _XRECT_CACHE


class HeadlessOverlay:
    name = "headless"

    def __init__(self, echo: bool = False):
        self.events: list[dict] = []
        self.echo = echo
        self._lock = threading.Lock()
        self.style: dict = {}
        self.listening_level = None

    def _emit(self, kind: str, **data) -> None:
        with self._lock:
            self.events.append({"kind": kind, **data})
        if self.echo:
            print(f"[overlay:{kind}] {data}")

    def show_text(self, text: str) -> None:
        self._emit("overlay_text", text=text)

    def set_listening(self, level) -> None:
        self.listening_level = level
        self._emit("listening", level=level)

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        self._emit("annotate", x=x, y=y, radius=radius, label=label)

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        if bg is not None:
            self.style["bg"] = _validate_color(bg)
        if fg is not None:
            self.style["fg"] = _validate_color(fg)
        if font_size is not None:
            self.style["font_size"] = _validate_font_size(font_size)
        self._emit("overlay_style", **self.style)

    def close(self) -> None:
        pass


class WaylandOverlay:
    """Wayland overlay via desktop notifications (daemon-agnostic).

    Uses `notify-send` (libnotify) -> whatever notification daemon the
    session runs (mako/swaync/dunst...). Text/annotations appear as
    notifications; set_style is validated+stored (daemon-specific
    visual styling is not applied here). Delivery failure is recorded
    (delivered=False), never crashes the session.
    Positioned rendering is impossible on this path by protocol: the
    Desktop Notifications spec/libnotify has no position hint —
    `notify-send --help` exposes only urgency/timeout/icon/category/
    generic hints, and placement is entirely daemon-controlled.
    Annotations therefore carry their coordinates as text
    ("◎ label (x, y)"); positioned circles exist only on the
    layer-shell and Tk/XWayland paths, which auto-resolution tries
    before this fallback.
    On Termux there is no Wayland notification daemon available
    (dunst is X11-only there; mako needs xproto/sd-bus-provider
    packages that Termux does not ship) — the notify path is proven
    against X11 dunst under Xvfb; on normal distros any daemon works.
    """

    name = "wayland"

    def __init__(self, notify_send: str = "notify-send"):
        if not os.environ.get("WAYLAND_DISPLAY"):
            raise BackendUnavailable(
                "Wayland overlay requires WAYLAND_DISPLAY (not set).")
        path = shutil.which(notify_send)
        if not path:
            raise BackendUnavailable(
                "notify-send not found: install libnotify and run a "
                "notification daemon (mako/swaync/dunst).")
        self._notify_send = path
        self.events: list[dict] = []
        self.style: dict = {}
        self.listening_level = None

    def _notify(self, summary: str, body: str = "") -> bool:
        argv = [self._notify_send, "-a", "OpenSkydive", summary]
        if body:
            argv.append(body)
        try:
            r = subprocess.run(argv, capture_output=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            return r.returncode == 0
        except Exception:
            return False

    def set_listening(self, level) -> None:
        """Documented no-op on the notify-send path (no positioned
        surface to draw the listening pill on; Tk is the primary
        visible path). The level is only stored."""
        self.listening_level = level

    def show_text(self, text: str) -> None:
        delivered = self._notify(text[:120])
        self.events.append({"kind": "overlay_text", "text": text,
                            "delivered": delivered})

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        delivered = self._notify(f"◎ {label or 'here'} ({x}, {y})",
                                 f"radius {radius}")
        self.events.append({"kind": "annotate", "x": x, "y": y,
                            "radius": radius, "label": label,
                            "delivered": delivered})

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        if bg is not None:
            self.style["bg"] = _validate_color(bg)
        if fg is not None:
            self.style["fg"] = _validate_color(fg)
        if font_size is not None:
            self.style["font_size"] = _validate_font_size(font_size)
        self.events.append({"kind": "overlay_style", **self.style})

    def close(self) -> None:
        pass


class LayerShellOverlay:
    """Native Wayland overlay via gtk-layer-shell (ctypes).

    A top-layer surface with a label; text/annotations set the label,
    set_style re-applies Gtk CSS (bg/fg/font-size). Must be created on
    the main thread (GTK apartment rule) and only when the Wayland
    socket really exists — gtk_init() is fatal without a display, so
    the socket path is checked first and init runs once per process.
    Live-verified under headless sway (screenshot changes on show).
    """

    name = "layer-shell"
    _gtk_initialized = False

    def __init__(self, on_stop=None):
        if threading.current_thread() is not threading.main_thread():
            raise BackendUnavailable(
                "layer-shell overlay must be created on the main thread "
                "(GTK apartment rule)")
        wd = os.environ.get("WAYLAND_DISPLAY")
        if not wd:
            raise BackendUnavailable(
                "layer-shell overlay requires WAYLAND_DISPLAY (not set).")
        sock = wd if "/" in wd else os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), wd)
        if not os.path.exists(sock):
            raise BackendUnavailable(f"Wayland socket not found: {sock}")
        import ctypes
        self._ctypes = ctypes
        try:
            self._gtk = ctypes.CDLL("libgtk-3.so.0")
        except OSError:
            self._gtk = ctypes.CDLL("libgtk-3.so")
        try:
            self._ls = ctypes.CDLL("libgtk-layer-shell.so.0")
        except OSError:
            try:
                self._ls = ctypes.CDLL("libgtk-layer-shell.so")
            except OSError as exc:
                raise BackendUnavailable(
                    "libgtk-layer-shell unavailable: install gtk-layer-shell "
                    "(Termux: pkg install gtk-layer-shell)") from exc
        self.on_stop = on_stop  # keyboard focus is none; stop via Esc/global grab
        self.events: list[dict] = []
        self.listening_level = None
        self.style: dict = {"bg": "#111827", "fg": "#f9fafb", "font_size": 13}
        self._last_text = ""
        self._provider_added = False
        self._annotation = None
        self._annotations: list[tuple[int, int, int, str]] = []
        self._annotate_win = None
        self._annotate_ok = False
        # Optional cairo/gobject for positioned circle annotations;
        # absent libraries degrade annotate() to the label-text path.
        self._gobject = self._cairo = None
        try:
            self._gobject = _load_gtk_lib(ctypes, "libgobject-2.0.so.0")
            self._cairo = _load_gtk_lib(ctypes, "libcairo.so.2")
            self._annotate_ok = self._gobject is not None and self._cairo is not None
        except Exception:
            self._annotate_ok = False
        self._setup()

    def _setup(self):
        c = self._ctypes
        gtk, ls = self._gtk, self._ls
        gtk.gtk_init.argtypes = [c.c_void_p, c.c_void_p]
        if not LayerShellOverlay._gtk_initialized:
            gtk.gtk_init(None, None)
            LayerShellOverlay._gtk_initialized = True
        for fn in ("gtk_window_new", "gtk_label_new", "gtk_css_provider_new",
                   "gdk_screen_get_default"):
            getattr(gtk, fn).restype = c.c_void_p
        gtk.gtk_window_new.argtypes = [c.c_int]
        ls.gtk_layer_init_for_window.argtypes = [c.c_void_p, c.c_int]
        ls.gtk_layer_set_anchor.argtypes = [c.c_void_p, c.c_int, c.c_int]
        gtk.gtk_container_add.argtypes = [c.c_void_p, c.c_void_p]
        gtk.gtk_widget_show_all.argtypes = [c.c_void_p]
        class _GdkRGBA(c.Structure):
            _fields_ = [("red", c.c_double), ("green", c.c_double),
                        ("blue", c.c_double), ("alpha", c.c_double)]
        self._GdkRGBA = _GdkRGBA
        gtk.gtk_widget_queue_draw.argtypes = [c.c_void_p]
        gtk.gtk_widget_queue_resize.argtypes = [c.c_void_p]
        gtk.gtk_widget_override_background_color.argtypes = [
            c.c_void_p, c.c_int, c.POINTER(_GdkRGBA)]
        gtk.gtk_widget_override_color.argtypes = [
            c.c_void_p, c.c_int, c.POINTER(_GdkRGBA)]
        gtk.gtk_widget_override_font.argtypes = [c.c_void_p, c.c_void_p]
        gtk.gtk_widget_destroy.argtypes = [c.c_void_p]
        gtk.gtk_label_set_text.argtypes = [c.c_void_p, c.c_char_p]
        gtk.gtk_events_pending.restype = c.c_int
        gtk.gtk_main_iteration_do.argtypes = [c.c_int]
        gtk.gtk_css_provider_load_from_data.argtypes = [
            c.c_void_p, c.c_char_p, c.c_long]
        gtk.gtk_style_context_add_provider_for_screen.argtypes = [
            c.c_void_p, c.c_void_p, c.c_uint]
        win = gtk.gtk_window_new(0)
        ls.gtk_layer_init_for_window(win, 2)  # TOP layer
        for edge in (0, 1, 2):  # LEFT, RIGHT, TOP anchors
            ls.gtk_layer_set_anchor(win, edge, 1)
        self._win = win
        self._label = gtk.gtk_label_new(b"")
        gtk.gtk_container_add(win, self._label)
        self._provider = gtk.gtk_css_provider_new()
        self._apply_css()
        gtk.gtk_widget_show_all(win)
        self.pump()
        if self._annotate_ok:
            try:
                self._setup_annotation_window()
            except Exception:
                self._annotate_ok = False
                self._annotate_win = None

    def _setup_annotation_window(self) -> None:
        """Fullscreen top-layer surface (all edges anchored) whose
        GtkDrawingArea paints every active annotation circle in
        absolute screen coordinates via cairo. Hidden until the
        first annotate()."""
        c = self._ctypes
        gtk, ls = self._gtk, self._ls
        gtk.gtk_drawing_area_new.restype = c.c_void_p
        gtk.gtk_box_new.restype = c.c_void_p
        gtk.gtk_box_new.argtypes = [c.c_int, c.c_int]
        gtk.gtk_box_pack_start.argtypes = [c.c_void_p, c.c_void_p,
                                           c.c_int, c.c_int, c.c_uint]
        gtk.gtk_widget_set_size_request.argtypes = [c.c_void_p, c.c_int, c.c_int]
        gtk.gtk_widget_set_name.argtypes = [c.c_void_p, c.c_char_p]
        gtk.gtk_widget_show.argtypes = [c.c_void_p]
        gtk.gtk_widget_hide.argtypes = [c.c_void_p]
        ls.gtk_layer_set_margin.argtypes = [c.c_void_p, c.c_int, c.c_int]
        win = gtk.gtk_window_new(0)
        ls.gtk_layer_init_for_window(win, 2)  # TOP layer
        for edge in (0, 1, 2, 3):             # LEFT, RIGHT, TOP, BOTTOM
            ls.gtk_layer_set_anchor(win, edge, 1)
        gtk.gtk_widget_set_name(win, b"os-annotate")
        area = gtk.gtk_drawing_area_new()
        gtk.gtk_container_add(win, area)
        # Transparent backgrounds (CSS rule + per-widget override) so
        # only the painted circles are visible.
        rgba_cls = self._GdkRGBA
        transparent = rgba_cls(0.0, 0.0, 0.0, 0.0)
        for w in (win, area):
            gtk.gtk_widget_override_background_color(w, 0, c.byref(transparent))
        # cairo draw signal via gobject. NB: g_signal_connect is a
        # macro in C; the exported symbol is g_signal_connect_data
        # (instance, detailed_signal, handler, data, destroy, flags).
        self._gobject.g_signal_connect_data.restype = c.c_ulong
        self._gobject.g_signal_connect_data.argtypes = [
            c.c_void_p, c.c_char_p, c.c_void_p, c.c_void_p, c.c_void_p,
            c.c_int]
        cb_t = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p, c.c_void_p)
        self._draw_cb = cb_t(self._on_annotation_draw)
        self._gobject.g_signal_connect_data(
            area, b"draw", c.cast(self._draw_cb, c.c_void_p), None, None, 0)
        self._annotate_win = win
        self._annotate_area = area

    def _on_annotation_draw(self, _widget, cr, _data) -> int:
        if self._annotations:
            _paint_annotations(_CairoDraw(self._cairo, cr), self._annotations)
        return 1  # TRUE: handled

    def _apply_overrides(self) -> None:
        """Per-widget color/font overrides (effective even where CSS
        provider parsing yields no rules on this GTK build)."""
        c = self._ctypes
        rgba_cls = self._GdkRGBA

        def rgba(hexvalue):
            h = hexvalue.lstrip("#")
            return rgba_cls(int(h[0:2], 16) / 255.0,
                            int(h[2:4], 16) / 255.0,
                            int(h[4:6], 16) / 255.0, 1.0)

        bg = rgba(self.style["bg"])
        fg = rgba(self.style["fg"])
        self._gtk.gtk_widget_override_background_color(
            self._win, 0, c.byref(bg))
        self._gtk.gtk_widget_override_color(
            self._label, 0, c.byref(fg))
        if getattr(self, "_pango", None) is None:
            self._pango = c.CDLL("libpango-1.0.so.0")
            self._pango.pango_font_description_from_string.restype = c.c_void_p
            self._pango.pango_font_description_from_string.argtypes = [c.c_char_p]
        desc = self._pango.pango_font_description_from_string(
            f"Sans {self.style['font_size']}".encode())
        if desc:
            self._gtk.gtk_widget_override_font(self._label, desc)
            self._gtk.gtk_widget_override_font(self._win, desc)

    def _apply_css(self):
        css = (f"window {{ background-color: {self.style['bg']}; }} "
               f"window#os-annotate {{ background-color: rgba(0,0,0,0); }} "
               f"label {{ color: {self.style['fg']}; "
               f"font-size: {self.style['font_size']}px; }}").encode()
        self._gtk.gtk_css_provider_load_from_data(self._provider, css, -1)
        if not self._provider_added:
            self._gtk.gtk_style_context_add_provider_for_screen(
                self._gtk.gdk_screen_get_default(), self._provider, 800)
            self._provider_added = True
        for w in (getattr(self, "_win", None), getattr(self, "_label", None)):
            if w:
                self._gtk.gtk_widget_queue_draw(w)
                self._gtk.gtk_widget_queue_resize(w)
        try:
            self._apply_overrides()
        except Exception:
            pass

    def pump(self) -> None:
        gtk = self._gtk
        for _ in range(100):
            if not gtk.gtk_events_pending():
                break
            gtk.gtk_main_iteration_do(False)

    def _set_label(self, text: str) -> None:
        self._last_text = text[:120]
        self._gtk.gtk_label_set_text(self._label,
                                     self._last_text.encode())
        self.pump()

    def set_listening(self, level) -> None:
        """Documented no-op on the layer-shell path (the listening
        pill is drawn by TkOverlay, the primary visible path). The
        level is only stored so pollers/tests can observe it."""
        self.listening_level = level

    def show_text(self, text: str) -> None:
        self._set_label(text)
        self.events.append({"kind": "overlay_text", "text": text,
                            "delivered": True})

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        """Positioned annotation (F5): appends to the active set
        painted on the fullscreen surface — multiple circles can be
        visible simultaneously (oldest dropped past the cap). Falls
        back to caption-bar text when cairo/gobject unavailable."""
        positioned = False
        if self._annotate_ok and self._annotate_win:
            try:
                r = max(1, int(radius))
                self._annotations.append((int(x), int(y), r, label))
                del self._annotations[:-32]  # cap: drop oldest
                self._annotation = self._annotations[-1]
                self._gtk.gtk_widget_queue_draw(self._annotate_area)
                self._gtk.gtk_widget_show_all(self._annotate_win)
                self.pump()
                positioned = True
            except Exception:
                positioned = False
        if not positioned:
            self._set_label(f"◎ {label or 'here'} ({x}, {y}) r={radius}")
        self.events.append({"kind": "annotate", "x": x, "y": y,
                            "radius": radius, "label": label,
                            "delivered": True, "positioned": positioned})

    def clear_annotations(self) -> None:
        self._annotations.clear()
        self._annotation = None
        if self._annotate_win:
            try:
                self._gtk.gtk_widget_hide(self._annotate_win)
            except Exception:
                pass
        self.pump()

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        if bg is not None:
            self.style["bg"] = _validate_color(bg)
        if fg is not None:
            self.style["fg"] = _validate_color(fg)
        if font_size is not None:
            self.style["font_size"] = _validate_font_size(font_size)
        self._apply_css()
        self.pump()
        self.events.append({"kind": "overlay_style", **self.style})

    def close(self) -> None:
        try:
            if self._annotate_win:
                self._gtk.gtk_widget_destroy(self._annotate_win)
                self._annotate_win = None
            self._gtk.gtk_widget_destroy(self._win)
            self.pump()
        except Exception:
            pass


class TkOverlay:
    """Transparent-ish always-on-top Tk window with canvas + STOP button.

    Requires tkinter and an X11/Wayland-XWayland display; construction
    fails with BackendUnavailable otherwise so callers can fall back.
    Tk objects must live in the thread that created them (Tcl apartment
    rule — a worker-thread mainloop raises RuntimeError, found by live
    Xvfb test), so this overlay draws synchronously and `pump()`s via
    ``update_idletasks``; the session calls it once per step.
    Also carries a persistent FloatingStatusWidget (_widget, a
    child toplevel) mirroring show_text/annotate pulses and the
    listening level; standalone-GUI mode never runs this overlay
    (cli.py forces headless there), so the two widgets never fight.
    """

    name = "tk"

    def __init__(self, on_stop=None, bg="#111827", fg="#f9fafb"):
        try:
            import tkinter as tk
        except Exception as exc:
            raise BackendUnavailable(f"tkinter unavailable: {exc}") from exc
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable("Tk overlay requires DISPLAY (X11/XWayland).")
        self._tk = tk
        self.on_stop = on_stop or (lambda: None)
        self.bg, self.fg = bg, fg
        self._font_size = 13
        self._tk_font = None
        self._glyph_ascent = 14
        self._glyph_descent = 3
        self._last_text = ""
        self.listening_level = None
        self._widget = None
        self._widget_busy_until = 0.0
        self.root = tk.Tk()
        self.root.title("OpenSkydive")
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.92)
        except Exception:
            pass
        self._apply_transparency()
        # Screen-sized borderless canvas (F5): annotation coordinates
        # are screen coordinates, so the canvas must span the display
        # at (0, 0) for circles to land on the target element.
        # (Transparency over the desktop is best-effort; see
        # _apply_transparency and the SPEC F5 limit.)
        self._screen_w = self.root.winfo_screenwidth()
        self._screen_h = self.root.winfo_screenheight()
        self.root.geometry(screen_geometry(self._screen_w, self._screen_h))
        try:
            self.root.overrideredirect(True)
        except Exception:
            pass
        self.canvas = tk.Canvas(self.root, width=self._screen_w,
                                height=self._screen_h, bg=bg,
                                highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        stop = tk.Button(self.root, text="■ Stop OpenSkydive (Esc Esc)",
                         command=self.on_stop, bg="#b91c1c", fg="white")
        # Default top-center below the floating widget (out of the
        # taskbar/dock corner) and draggable anywhere by the user.
        _sx, _sy = stop_button_default_pos(self._screen_w, self._screen_h)
        stop.place(x=_sx, y=_sy, anchor="n")
        self._stop_button = stop
        stop._drag_off = None
        stop._dragged = False

        def _stop_press(ev):
            stop._drag_off = (ev.x_root - stop.winfo_x(),
                              ev.y_root - stop.winfo_y())
            stop._dragged = False

        def _stop_motion(ev):
            off = getattr(stop, "_drag_off", None)
            if off is None:
                return
            nx = int(ev.x_root - off[0])
            ny = int(ev.y_root - off[1])
            if abs(nx - stop.winfo_x()) > 2 or abs(ny - stop.winfo_y()) > 2:
                stop._dragged = True
            nx = max(0, min(max(0, self._screen_w - 40), nx))
            ny = max(0, min(max(0, self._screen_h - 24), ny))
            stop.place_configure(x=nx, y=ny, anchor="nw")
            self._update_shape()

        def _stop_release(_ev):
            # A drag must not fire the stop command.
            if getattr(stop, "_dragged", False):
                stop._dragged = False
                return "break"
            stop._drag_off = None

        stop.bind("<ButtonPress-1>", _stop_press)
        stop.bind("<B1-Motion>", _stop_motion)
        stop.bind("<ButtonRelease-1>", _stop_release)
        self._shape_dpy = None
        self._shape_lib = None
        # Persistent floating status pill: a separate borderless
        # topmost child toplevel (top-center, draggable; own XShape
        # is untouched — shaping below only applies to the
        # fullscreen canvas/root). Best-effort: on failure the
        # overlay works without it.
        try:
            from .widget import FloatingStatusWidget
            self._widget = FloatingStatusWidget(self.root, tk=tk)
        except Exception:
            self._widget = None
        self.pump()
        self._update_shape()

    def _apply_transparency(self) -> None:
        """Best-effort transparent-over-desktop (F5 gap): ask Tk to make
        the canvas background colour fully transparent. Supported on
        some platforms/Tk builds (Windows/macOS; X11 depends on the
        visual); silently ignored elsewhere, where the alpha window
        remains the fallback. Never raises."""
        try:
            self.root.attributes("-transparentcolor", self.bg)
        except Exception:
            pass

    # -- XShape transparency (F5) -------------------------------------
    def _shape_connection(self):
        """Lazy (dpy, libXext, ctypes) for XShape, or None when the
        extension/library is unavailable (alpha fallback stands)."""
        if self._shape_dpy is not None:
            return (self._shape_dpy, self._shape_lib, self._ctypes) \
                if self._shape_dpy else None
        self._shape_dpy = False
        try:
            import ctypes
            self._ctypes = ctypes

            def _load(names):
                last = None
                for n in names:
                    try:
                        return ctypes.CDLL(n)
                    except OSError as exc:
                        last = exc
                raise last

            x11 = _load(("libX11.so.6", "libX11.so"))
            xext = _load(("libXext.so.6", "libXext.so"))
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XFlush.argtypes = [ctypes.c_void_p]
            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return None
            xext.XShapeQueryExtension.restype = ctypes.c_int
            xext.XShapeQueryExtension.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int)]
            evt0, evt1, err0, err1 = (ctypes.c_int() for _ in range(4))
            if not xext.XShapeQueryExtension(dpy, ctypes.byref(evt0),
                                             ctypes.byref(evt1),
                                             ctypes.byref(err0),
                                             ctypes.byref(err1)):
                x11.XCloseDisplay(dpy)
                return None
            rect_t = _xrectangle_type()
            xext.XShapeCombineRectangles.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                ctypes.c_int, ctypes.c_int,
                ctypes.POINTER(rect_t), ctypes.c_int,
                ctypes.c_int, ctypes.c_int]
            self._shape_dpy, self._shape_lib = dpy, xext
            self._shape_x11 = x11
            return dpy, xext, ctypes
        except Exception:
            return None

    def _canvas_rects(self) -> list[tuple[int, int, int, int]]:
        """Shape rects in canvas-window coordinates: ovals use
        glyph-perfect ring rects (hollow center/corners excluded);
        other items (text) use their tight bounding boxes."""
        rects = []
        for item in self.canvas.find_all():
            try:
                if self.canvas.type(item) == "oval":
                    coords = self.canvas.coords(item)
                    if len(coords) == 4:
                        try:
                            sw = float(self.canvas.itemcget(item, "width"))
                        except Exception:
                            sw = 4.0
                        rects.extend(_oval_ring_rects(
                            coords[0], coords[1], coords[2], coords[3],
                            stroke_width=sw))
                        continue
            except Exception:
                pass
            try:
                if self.canvas.type(item) == "text":
                    txt = str(self.canvas.itemcget(item, "text") or "")
                    if len(txt) > 1 and getattr(self, "_tk_font", None) is not None:
                        # Multi-char label: per-char ink rects (FT
                        # fractions, else heuristic) over split cells.
                        bb = self.canvas.bbox(item)
                        if bb:
                            widths = [self._tk_font.measure(ch) for ch in txt]
                            for ch, cell in _char_cells(bb, txt, widths):
                                rects.extend(_ink_rects_for_char(
                                    cell, ch, cell[0], cell[2] - cell[0],
                                    self._glyph_ascent, self._glyph_descent))
                            continue
                    if len(txt) == 1:
                        bb = self.canvas.bbox(item)
                        if bb:
                            rects.extend(_ink_rects_for_char(
                                bb, txt, bb[0] + 1, max(1, bb[2] - bb[0] - 2),
                                self._glyph_ascent, self._glyph_descent))
                            continue
            except Exception:
                pass
            bb = self.canvas.bbox(item)
            if bb:
                rects.append((bb[0], bb[1], bb[2] - bb[0], bb[3] - bb[1]))
        return [(x, y, w, h) for x, y, w, h in rects if w > 0 and h > 0]

    def _update_shape(self) -> None:
        """Shape to only drawn marks (bounding + input), so the desktop
        shows through and clicks pass through elsewhere. X11 shapes do
        not clip child windows, so BOTH windows are shaped: the canvas
        (the fullscreen child) to the drawing rects, and the root to
        the drawings (root coords) plus the stop button. Best-effort:
        any failure leaves the plain alpha window. Never raises."""
        try:
            conn = self._shape_connection()
            if conn is None:
                return
            dpy, xext, ctypes = conn
            rect_t = _xrectangle_type()

            def _combine(win, rects):
                arr = ((rect_t * len(rects))(*[rect_t(x, y, w, h)
                                               for x, y, w, h in rects])
                       if rects else None)
                for kind in (0, 2):  # ShapeBounding, ShapeInput
                    xext.XShapeCombineRectangles(dpy, win, kind, 0, 0, arr,
                                                 len(rects), 0, 0)

            canvas_rects = self._canvas_rects()
            _combine(self.canvas.winfo_id(), canvas_rects)
            try:
                ox = self.canvas.winfo_rootx() - self.root.winfo_rootx()
                oy = self.canvas.winfo_rooty() - self.root.winfo_rooty()
            except Exception:
                ox = oy = 0
            root_rects = [(x + ox, y + oy, w, h)
                          for x, y, w, h in canvas_rects]
            btn = self._stop_button
            bw, bh = btn.winfo_width(), btn.winfo_height()
            if bw > 1 and bh > 1:
                root_rects.append((btn.winfo_x(), btn.winfo_y(), bw, bh))
            _combine(self.root.winfo_id(), root_rects)
            # (toplevel ancestor shaped just below)
            # Tk's widget root is a child of a frame/toplevel window
            # (XQueryTree parent chain) — THAT window is the fullscreen
            # layer actually composited on screen, so shape it too
            # (live-probed: root winfo_id != top-level X window id).
            top_id = self._toplevel_id()
            if top_id and top_id != self.root.winfo_id():
                _combine(top_id, root_rects)
            self._shape_x11.XFlush(dpy)
        except Exception:
            pass

    def _toplevel_id(self) -> int | None:
        """XID of the top-level ancestor of the Tk root widget, via
        XQueryTree (cached; hierarchy is stable after mapping)."""
        cached = getattr(self, "_toplevel_cache", None)
        if cached:
            return cached
        try:
            ctypes = self._ctypes
            x11 = self._shape_x11
            dpy = self._shape_dpy
            x11.XDefaultScreen.restype = ctypes.c_int
            x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
            x11.XRootWindow.restype = ctypes.c_ulong
            x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XQueryTree.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                ctypes.POINTER(ctypes.c_uint)]
            screen_root = x11.XRootWindow(dpy, x11.XDefaultScreen(dpy))
            win = self.root.winfo_id()
            for _ in range(16):
                root_ret, parent_ret = ctypes.c_ulong(), ctypes.c_ulong()
                kids = ctypes.POINTER(ctypes.c_ulong)()
                n = ctypes.c_uint(0)
                if not x11.XQueryTree(dpy, win, ctypes.byref(root_ret),
                                      ctypes.byref(parent_ret),
                                      ctypes.byref(kids), ctypes.byref(n)):
                    return None
                if parent_ret.value in (0, screen_root):
                    self._toplevel_cache = win
                    return win
                win = parent_ret.value
            return None
        except Exception:
            return None

    # -- floating status widget --------------------------------------
    def _sync_widget(self, text=None, *, busy=None) -> None:
        """Mirror overlay state into the floating widget (never
        raises): `text=None` preserves the widget's current text
        (falling back to the caption, then "Ready"); `busy=None`
        derives from the show_text/annotate pulse window
        (_widget_busy_until). The listening level always mirrors
        self.listening_level.

        While a listening level is present the widget is pinned to
        "Listening"/busy: the ~2s busy-pulse expiry applies only
        when NOT listening, so show_text/annotate pulses (and pump
        ticks after they lapse) can never expire or rename the
        listening pill. Only set_listening(None) releases it (back
        to the caption/pulse state)."""
        widget = getattr(self, "_widget", None)
        if widget is None:
            return
        if self.listening_level is not None:
            text = "Listening"
            busy = True
        else:
            if text is None:
                text = getattr(widget, "text", "") or self._last_text or "Ready"
            if busy is None:
                busy = time.monotonic() < getattr(
                    self, "_widget_busy_until", 0.0)
        try:
            widget.set_status(text, busy=bool(busy),
                              level=self.listening_level)
            widget.tick()
        except Exception:
            pass

    def _pulse_widget(self, text=None) -> None:
        """Busy-pulse the widget for ~2s (show_text/annotate)."""
        self._widget_busy_until = time.monotonic() + 2.0
        self._sync_widget(text, busy=True)

    def pump(self) -> None:
        try:
            self.root.update_idletasks()
            self.root.update()
        except Exception:
            pass
        self._sync_widget()

    def _draw_caption(self) -> None:
        # Replace only caption items — annotations must survive text
        # updates (previously delete("all") wiped every circle).
        # Per-glyph items (F5): spaces get no item, so their columns
        # stay outside the XShape region (transparent gaps).
        self.canvas.delete(CAPTION_TAG)
        try:
            import tkinter.font as tkfont
            font = tkfont.Font(root=self.root, family="TkDefaultFont",
                               size=self._font_size)
            layout = _caption_layout(self._last_text, font.measure, x0=12)
            self._tk_font = font
            metrics = font.metrics()
            self._glyph_ascent = int(metrics.get("ascent", self._glyph_ascent))
            self._glyph_descent = int(metrics.get("descent", self._glyph_descent))
        except Exception:
            layout = None
        if layout is None:
            self.canvas.create_text(12, 24, anchor="nw", fill=self.fg,
                                    text=self._last_text, tags=CAPTION_TAG,
                                    font=("TkDefaultFont", self._font_size))
            return
        for ch, x in layout:
            self.canvas.create_text(x, 24, anchor="nw", fill=self.fg,
                                    text=ch, tags=CAPTION_TAG,
                                    font=("TkDefaultFont", self._font_size))

    def show_text(self, text: str) -> None:
        self._last_text = text[:120]
        self._draw_caption()
        self._pulse_widget(self._last_text)
        self.pump()
        self._update_shape()

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        if bg is not None:
            self.bg = _validate_color(bg)
            self.canvas.config(bg=self.bg)
            self._apply_transparency()
        if fg is not None:
            self.fg = _validate_color(fg)
        if font_size is not None:
            self._font_size = _validate_font_size(font_size)
        if self._last_text:
            self._draw_caption()
        self.pump()
        self._update_shape()

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                outline="#facc15", width=4, tags=ANNOTATE_TAG)
        if label:
            self.canvas.create_text(x, y - radius - 10, fill="#facc15",
                                    text=label, tags=ANNOTATE_TAG)
        self._pulse_widget()
        self.pump()
        self._update_shape()

    def clear_annotations(self) -> None:
        """Drop annotation circles only — the listening pill and
        the floating widget's listening state are untouched (pump()
        re-syncs them while a level is present)."""
        self.canvas.delete(ANNOTATE_TAG)
        self.pump()
        self._update_shape()

    def set_listening(self, level) -> None:
        """Realtime listening pill (bottom-right, above the stop
        button strip): a rectangle + "Listening" text + 5 vertical
        bars whose heights scale with `level` (with a slight
        deterministic per-bar variation). None clears the pill."""
        self.listening_level = level
        self.canvas.delete(LISTEN_TAG)
        # Canvas pill is a FALLBACK only: when the floating widget
        # exists it is the single listening indicator (drawing both
        # duplicated the UI, user-reported 2026-12-16).
        if level is not None and getattr(self, "_widget", None) is None:
            try:
                lvl = max(0.0, min(1.0, float(level)))
            except (TypeError, ValueError):
                lvl = 0.0
            pill_w, pill_h = 170, 36
            x2 = max(pill_w, self._screen_w - 16)
            x1 = x2 - pill_w
            y2 = max(pill_h, self._screen_h - 56)
            y1 = y2 - pill_h
            cy = (y1 + y2) / 2.0
            self.canvas.create_rectangle(
                x1, y1, x2, y2, fill="#1F2937", outline="#FBBF24",
                width=2, tags=LISTEN_TAG)
            self.canvas.create_text(
                x1 + 12, cy, anchor="w", fill=self.fg, text="Listening",
                tags=LISTEN_TAG, font=("TkDefaultFont", self._font_size))
            for i in range(5):
                variation = 0.85 + 0.07 * ((i * 2 + 1) % 3)
                # Idle floor (~0.15): a persistent level of 0.0
                # (between audio steps) still draws visible bars.
                bar_h = max(2, int(round(
                    20 * max(lvl, 0.15) * variation)))
                bar_h = min(bar_h, pill_h - 12)
                bx = x1 + 100 + i * 12
                self.canvas.create_rectangle(
                    bx, cy - bar_h / 2.0, bx + 5, cy + bar_h / 2.0,
                    fill="#FBBF24", outline="", tags=LISTEN_TAG)
        if level is not None:
            self._sync_widget("Listening", busy=False)
        else:
            self._sync_widget(self._last_text or "Ready")
        self.pump()
        self._update_shape()

    def close(self) -> None:
        widget = getattr(self, "_widget", None)
        if widget is not None:
            try:
                widget.close()
            except Exception:
                pass
            self._widget = None
        try:
            if getattr(self, "_shape_dpy", None):
                self._shape_x11.XCloseDisplay(self._shape_dpy)
                self._shape_dpy = False
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


def resolve_overlay(kind: str, on_stop=None):
    kind = (kind or "auto").lower()
    if kind == "headless":
        return HeadlessOverlay(), "headless overlay (events only)"
    if kind == "tk":
        return TkOverlay(on_stop=on_stop), "tk overlay window"
    if kind == "wayland":
        return WaylandOverlay(), "wayland overlay (notify-send)"
    if kind == "layer-shell":
        return LayerShellOverlay(on_stop=on_stop), "wayland layer-shell overlay"
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            try:
                return (LayerShellOverlay(on_stop=on_stop),
                        "wayland layer-shell overlay (gtk-layer-shell)")
            except BackendUnavailable:
                pass
            # Positioned rendering before text-only notify: Tk via
            # XWayland (DISPLAY is usually exported there too).
            if os.environ.get("DISPLAY"):
                try:
                    return (TkOverlay(on_stop=on_stop),
                            "tk overlay window (XWayland)")
                except BackendUnavailable:
                    pass
            try:
                return WaylandOverlay(), "wayland overlay (notify-send)"
            except BackendUnavailable:
                pass
        if os.environ.get("DISPLAY"):
            try:
                return TkOverlay(on_stop=on_stop), "tk overlay window"
            except BackendUnavailable as exc:
                return HeadlessOverlay(), f"headless overlay fallback: {exc}"
        return HeadlessOverlay(), "headless overlay (no DISPLAY)"
    raise BackendUnavailable(f"unknown overlay: {kind!r}")
