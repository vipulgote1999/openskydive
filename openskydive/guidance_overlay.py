"""Separate on-screen guidance surface (Freefall-style "writes the step").

A transparent, always-on-top, click-through X11 plane that floats over any
application and renders:
- one rounded white guidance card with wrapped dark text (optional x/y,
  font size, style colours, timeout), with a small accent dot;
- positioned annotation rings with optional short labels.

It never takes focus or intercepts input (override-redirect, no input
hint, empty ShapeInput).  On a composited X11 display it uses a 32-bit
ARGB window with per-pixel alpha (soft rounded corners + shadow); on a
24-bit display it falls back to an XShape bitmap mask.  Updates happen in
a dedicated daemon thread; drawing is Pillow RGBA.

This is the desktop narration surface used by GUI sessions whose normal
overlay is headless, and by Tk/CLI sessions for richer cards.
"""
from __future__ import annotations

import ctypes
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from .overlay import _validate_color

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    _PIL_AVAILABLE = True
except Exception:  # pragma: no cover - Pillow optional at import time
    Image = ImageDraw = ImageFilter = ImageFont = None  # type: ignore
    _PIL_AVAILABLE = False

DEFAULT_FONT_SIZE = 18
MIN_FONT_SIZE = 10
MAX_FONT_SIZE = 48
MAX_TEXT_CHARS = 420
MAX_LINES = 12
CARD_MAX_WIDTH = 560
CARD_PADDING_X = 18
CARD_PADDING_Y = 14
CARD_RADIUS = 18
DOT_SPACE = 16
LINE_HEIGHT_FACTOR = 1.38
DEFAULT_BG = "#fafaf7"
DEFAULT_FG = "#111827"
ACCENT = "#ff6233"

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)
_FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
)


def _load_font(size: int, bold: bool = False):
    if not _PIL_AVAILABLE:
        return None
    size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, int(size)))
    candidates = (_FONT_BOLD_CANDIDATES if bold else ()) + _FONT_CANDIDATES
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _measure(text: str, font) -> float:
    if font is None:
        return float(len(text)) * 9.0
    try:
        return float(font.getlength(text))
    except Exception:
        try:
            box = font.getbbox(text)
            return float(box[2] - box[0])
        except Exception:
            return float(len(text)) * 9.0


def wrap_guidance_text(text: str, font, max_width: float,
                       *, max_chars: int = MAX_TEXT_CHARS,
                       max_lines: int = MAX_LINES) -> list[str]:
    """Wrap text into lines no wider than max_width (pixel measured)."""
    text = re.sub(r"\s+", " ", str(text or "").replace("\r", " ")).strip()
    if not text:
        return []
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    lines: list[str] = []
    for para in text.split("\n"):
        words = para.split(" ")
        cur = ""
        for word in words:
            if not word:
                continue
            trial = word if not cur else f"{cur} {word}"
            if _measure(trial, font) <= max_width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        if lines:
            lines[-1] = lines[-1].rstrip()[: max(1, len(lines[-1]) - 1)] + "…"
    return lines


@dataclass
class GuidanceCardLayout:
    lines: list[str]
    font_size: int
    width: int
    height: int
    text_width: int


def layout_guidance_card(text: str, *, font_size: int = DEFAULT_FONT_SIZE,
                         max_width: int = CARD_MAX_WIDTH,
                         screen_width: int = 1920) -> GuidanceCardLayout:
    """Pure layout for one guidance card (also used by tests/preview)."""
    size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, int(font_size or DEFAULT_FONT_SIZE)))
    font = _load_font(size)
    effective_max = max(180, min(int(max_width),
                                 int(screen_width * 0.62)))
    text_max = max(80, effective_max - 2 * CARD_PADDING_X - DOT_SPACE)
    lines = wrap_guidance_text(text, font, text_max) or [""]
    line_w = max((_measure(line, font) for line in lines), default=0.0)
    card_w = max(160, min(effective_max,
                          int(math.ceil(line_w)) + 2 * CARD_PADDING_X + DOT_SPACE))
    line_h = int(round(size * LINE_HEIGHT_FACTOR))
    card_h = len(lines) * line_h + 2 * CARD_PADDING_Y
    return GuidanceCardLayout(lines=lines, font_size=size, width=card_w,
                              height=card_h, text_width=int(math.ceil(line_w)))


def _rgb(color: str, fallback=(17, 24, 39)) -> tuple[int, int, int]:
    try:
        c = str(color or "").strip().lower()
        if re.fullmatch(r"#[0-9a-f]{6}", c):
            return (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16))
        named = {
            "white": (255, 255, 255), "black": (0, 0, 0),
            "red": (220, 38, 38), "green": (22, 163, 74),
            "blue": (37, 99, 235), "yellow": (234, 179, 8),
            "orange": (255, 98, 51), "purple": (147, 51, 234),
            "pink": (236, 72, 153), "cyan": (6, 182, 212),
            "gray": (107, 114, 128), "grey": (107, 114, 128),
            "magenta": (217, 70, 239),
        }
        return named.get(c, fallback)
    except Exception:
        return fallback


def place_guidance_card(card_w: int, card_h: int, screen_w: int, screen_h: int,
                        x: int | None = None,
                        y: int | None = None) -> tuple[int, int]:
    """Clamp/choose card top-left in screen pixels."""
    pad = 8
    if x is None or y is None:
        dx = max(pad, (int(screen_w) - int(card_w)) // 2)
        dy = max(64, int(int(screen_h) * 0.10))
        x = dx if x is None else x
        y = dy if y is None else y
    x = max(pad, min(max(pad, int(screen_w) - int(card_w) - pad), int(x)))
    y = max(pad, min(max(pad, int(screen_h) - int(card_h) - pad), int(y)))
    return x, y


def render_guidance_rgba(screen_w: int, screen_h: int, *, text: str = "",
                         x: int | None = None, y: int | None = None,
                         font_size: int = DEFAULT_FONT_SIZE,
                         bg: str = DEFAULT_BG, fg: str = DEFAULT_FG,
                         annotations: list[tuple[int, int, int, str]] | None = None):
    """Render all active guidance marks on a transparent full-screen RGBA canvas."""
    if not _PIL_AVAILABLE:
        raise RuntimeError("Pillow required for guidance overlay")
    sw, sh = max(1, int(screen_w)), max(1, int(screen_h))
    canvas = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    for (ax, ay, radius, label) in (annotations or []):
        r = max(6, int(radius))
        draw.ellipse((ax - r, ay - r, ax + r, ay + r),
                     outline=(255, 98, 51, 255), width=4)
        if label:
            lf = _load_font(14, bold=True)
            lw = int(math.ceil(_measure(label, lf))) + 18
            lh = 26
            lx = max(6, min(sw - lw - 6, ax - lw // 2))
            ly = max(6, ay - r - lh - 8)
            draw.rounded_rectangle((lx + 1, ly + 2, lx + lw + 1, ly + lh + 2),
                                   radius=8, fill=(0, 0, 0, 45))
            draw.rounded_rectangle((lx, ly, lx + lw, ly + lh), radius=8,
                                   fill=(250, 250, 247, 248),
                                   outline=(17, 24, 39, 30), width=1)
            draw.text((lx + 9, ly + 5), label, font=lf, fill=(17, 24, 39, 255))

    if str(text or "").strip():
        layout = layout_guidance_card(
            text, font_size=font_size, screen_width=sw)
        w, h = layout.width, layout.height
        cx, cy = place_guidance_card(w, h, sw, sh, x=x, y=y)
        font = _load_font(layout.font_size)
        pad = 24
        sprite = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        # Soft shadow + rounded white card.
        shadow = Image.new("L", (w + pad * 2, h + pad * 2), 0)
        sd = ImageDraw.Draw(shadow)
        sd.rounded_rectangle((pad, pad + 4, pad + w, pad + h),
                             radius=CARD_RADIUS, fill=95)
        try:
            shadow = shadow.filter(ImageFilter.GaussianBlur(9))
        except Exception:
            pass
        shadow_rgba = Image.new("RGBA", shadow.size, (0, 0, 0, 0))
        black = Image.new("RGBA", shadow.size, (0, 0, 0, 255))
        shadow_rgba.paste(black, (0, 0), shadow)
        sprite.alpha_composite(shadow_rgba)
        d = ImageDraw.Draw(sprite)
        br, bgc, bb = _rgb(bg, (250, 250, 247))
        fr, fgc, fb = _rgb(fg, (17, 24, 39))
        d.rounded_rectangle((pad, pad, pad + w - 1, pad + h - 1),
                            radius=CARD_RADIUS, fill=(br, bgc, bb, 248),
                            outline=(fr, fgc, fb, 32), width=1)
        line_h = int(round(layout.font_size * LINE_HEIGHT_FACTOR))
        ty = pad + CARD_PADDING_Y
        for i, line in enumerate(layout.lines):
            d.text((pad + CARD_PADDING_X, ty), line, font=font,
                   fill=(fr, fgc, fb, 255))
            if i == len(layout.lines) - 1:
                line_w = _measure(line, font)
                dot_x = pad + CARD_PADDING_X + line_w + 8
                dot_y = ty + layout.font_size * 0.62
                dr, dg, db = _rgb(ACCENT, (255, 98, 51))
                d.ellipse((dot_x - 4, dot_y - 4, dot_x + 4, dot_y + 4),
                          fill=(dr, dg, db, 235))
            ty += line_h
        sx = cx - pad
        sy = cy - pad
        x0, y0 = max(0, sx), max(0, sy)
        x1 = min(sw, sx + sprite.width)
        y1 = min(sh, sy + sprite.height)
        if x1 > x0 and y1 > y0:
            crop = sprite.crop((x0 - sx, y0 - sy, x1 - sx, y1 - sy))
            canvas.alpha_composite(crop, (x0, y0))
    return canvas, (cx, cy, w, h) if str(text or "").strip() else None


class GuidanceOverlay:
    """Threaded transparent X11 guidance surface (see module docstring)."""

    name = "guidance-x11"

    def __init__(self, env=None):
        self._env = os.environ if env is None else env
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._error = ""
        self._render_mode = ""
        self._visible = False
        self._text = ""
        self._x: int | None = None
        self._y: int | None = None
        self._font_size = DEFAULT_FONT_SIZE
        self._timeout: float | None = None
        self._expires: float | None = None
        self._bg = DEFAULT_BG
        self._fg = DEFAULT_FG
        self._annotations: list[tuple[int, int, int, str]] = []
        self._dirty = False
        self._screen = (0, 0)
        self._last_layout = None

    # -- public API ------------------------------------------------------
    def start(self) -> bool:
        if self._started:
            return True
        if not _PIL_AVAILABLE:
            raise RuntimeError("Pillow unavailable for guidance overlay")
        if not (self._env.get("DISPLAY") or os.environ.get("DISPLAY")):
            raise RuntimeError("guidance overlay requires DISPLAY (X11)")
        self._thread = threading.Thread(
            target=self._run, name="openskydive-guidance-overlay", daemon=True)
        self._started = True
        self._thread.start()
        # Wait briefly for X setup result.
        deadline = time.monotonic() + 3.0
        with self._cond:
            while not self._render_mode and not self._error and time.monotonic() < deadline:
                self._cond.wait(0.05)
            if self._error:
                err = self._error
                self._started = False
                raise RuntimeError(err)
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)

    close = stop

    def show_text(self, text: str, *, x: int | None = None, y: int | None = None,
                  font_size: int | None = None, timeout: float | None = None) -> None:
        with self._cond:
            self._text = str(text or "")[:MAX_TEXT_CHARS]
            self._x = None if x is None else max(0, int(x))
            self._y = None if y is None else max(0, int(y))
            if font_size is not None:
                self._font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE,
                                                         int(font_size)))
            self._timeout = (None if timeout is None
                             else max(0.0, float(timeout)))
            self._expires = ((time.monotonic() + self._timeout)
                             if self._timeout else None)
            self._dirty = True
            self._cond.notify_all()

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        with self._cond:
            self._annotations.append(
                (max(0, int(x)), max(0, int(y)), max(4, int(radius)),
                 str(label or "")[:80]))
            self._dirty = True
            self._cond.notify_all()

    def clear_annotations(self) -> None:
        with self._cond:
            if self._annotations:
                self._annotations = []
                self._dirty = True
                self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._text = ""
            self._timeout = None
            self._expires = None
            self._annotations = []
            self._dirty = True
            self._cond.notify_all()

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        with self._cond:
            if bg is not None:
                self._bg = _validate_color(bg)
            if fg is not None:
                self._fg = _validate_color(fg)
            if font_size is not None:
                self._font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE,
                                                         int(font_size)))
            self._dirty = True
            self._cond.notify_all()

    def status(self) -> dict[str, Any]:
        with self._cond:
            return {
                "started": self._started,
                "render_mode": self._render_mode,
                "error": self._error,
                "visible": self._visible,
                "has_text": bool(self._text),
                "annotations": len(self._annotations),
                "screen": self._screen,
                "layout": self._last_layout,
            }

    # -- X11 worker ------------------------------------------------------
    def _run(self) -> None:
        ct = ctypes
        x11 = xext = dpy = win = gc = None
        root = 0
        use_argb = False
        cmap = 0
        ximage = None
        ximage_buf = None
        sw = sh = 0
        try:
            def _load(names):
                last = None
                for n in names:
                    try:
                        return ct.CDLL(n)
                    except OSError as exc:
                        last = exc
                raise last or OSError("library unavailable")

            x11 = _load(("libX11.so.6", "libX11.so"))
            xext = _load(("libXext.so.6", "libXext.so"))
            vp, ul, ci = ct.c_void_p, ct.c_ulong, ct.c_int

            class XSetWindowAttributes(ct.Structure):
                _fields_ = [
                    ("background_pixmap", ul), ("background_pixel", ul),
                    ("border_pixmap", ul), ("border_pixel", ul),
                    ("bit_gravity", ci), ("win_gravity", ci),
                    ("backing_store", ci), ("backing_planes", ul),
                    ("backing_pixel", ul), ("save_under", ci),
                    ("event_mask", ct.c_long), ("do_not_propagate_mask", ct.c_long),
                    ("override_redirect", ci), ("colormap", ul), ("cursor", ul),
                ]

            class XVisualInfo(ct.Structure):
                _fields_ = [
                    ("visual", vp), ("visualid", ul), ("screen", ci),
                    ("depth", ci), ("c_class", ci), ("red_mask", ul),
                    ("green_mask", ul), ("blue_mask", ul),
                    ("colormap_size", ci), ("bits_per_rgb", ci),
                ]

            class XImageHdr(ct.Structure):
                _fields_ = [
                    ("width", ci), ("height", ci), ("xoffset", ci),
                    ("format", ci), ("data", vp), ("byte_order", ci),
                    ("bitmap_unit", ci), ("bitmap_bit_order", ci),
                    ("bitmap_pad", ci), ("depth", ci), ("bytes_per_line", ci),
                    ("bits_per_pixel", ci),
                ]

            x11.XOpenDisplay.restype = vp
            x11.XOpenDisplay.argtypes = [ct.c_char_p]
            x11.XCloseDisplay.argtypes = [vp]
            x11.XDefaultScreen.restype = ci
            x11.XDefaultScreen.argtypes = [vp]
            x11.XRootWindow.restype = ul
            x11.XRootWindow.argtypes = [vp, ci]
            x11.XDefaultVisual.restype = vp
            x11.XDefaultVisual.argtypes = [vp, ci]
            x11.XDefaultDepth.restype = ci
            x11.XDefaultDepth.argtypes = [vp, ci]
            x11.XCreateWindow.restype = ul
            x11.XCreateWindow.argtypes = [vp, ul, ci, ci, ct.c_uint, ct.c_uint,
                                           ct.c_uint, ci, ct.c_uint, vp, ul, vp]
            x11.XCreateSimpleWindow.restype = ul
            x11.XCreateSimpleWindow.argtypes = [vp, ul, ci, ci, ct.c_uint,
                                                 ct.c_uint, ct.c_uint, ul, ul]
            x11.XCreateColormap.restype = ul
            x11.XCreateColormap.argtypes = [vp, ul, vp, ci]
            x11.XFreeColormap.argtypes = [vp, ul]
            x11.XChangeWindowAttributes.argtypes = [vp, ul, ul,
                                                    ct.POINTER(XSetWindowAttributes)]
            x11.XStoreName.argtypes = [vp, ul, ct.c_char_p]
            x11.XSelectInput.argtypes = [vp, ul, ct.c_long]
            x11.XMapRaised.argtypes = [vp, ul]
            x11.XUnmapWindow.argtypes = [vp, ul]
            x11.XRaiseWindow.argtypes = [vp, ul]
            x11.XDestroyWindow.argtypes = [vp, ul]
            x11.XCreateGC.restype = vp
            x11.XCreateGC.argtypes = [vp, ul, ul, vp]
            x11.XFreeGC.argtypes = [vp, vp]
            x11.XFlush.argtypes = [vp]
            x11.XSync.argtypes = [vp, ci]
            x11.XDisplayWidth.restype = ci
            x11.XDisplayWidth.argtypes = [vp, ci]
            x11.XDisplayHeight.restype = ci
            x11.XDisplayHeight.argtypes = [vp, ci]
            x11.XInternAtom.restype = ul
            x11.XInternAtom.argtypes = [vp, ct.c_char_p, ci]
            x11.XGetSelectionOwner.restype = ul
            x11.XGetSelectionOwner.argtypes = [vp, ul]
            x11.XMatchVisualInfo.restype = ci
            x11.XMatchVisualInfo.argtypes = [vp, ci, ci, ci, vp]
            x11.XChangeProperty.argtypes = [vp, ul, ul, ul, ci, ci, vp, ci]
            x11.XCreateImage.restype = vp
            x11.XCreateImage.argtypes = [vp, vp, ct.c_uint, ci, ci, vp,
                                         ct.c_uint, ct.c_uint, ci, ci]
            x11.XPutImage.argtypes = [vp, ul, vp, vp, ci, ci, ci, ci,
                                      ct.c_uint, ct.c_uint]
            x11.XDestroyImage.argtypes = [vp]

            from .cursor_overlay import _xrectangle_type
            rect_t = _xrectangle_type(ct)
            xext.XShapeQueryExtension.restype = ci
            xext.XShapeQueryExtension.argtypes = [vp, ct.POINTER(ci), ct.POINTER(ci),
                                                  ct.POINTER(ci), ct.POINTER(ci)]
            xext.XShapeCombineRectangles.argtypes = [
                vp, ul, ci, ci, ci, ct.POINTER(rect_t), ci, ci, ci]
            xext.XShapeCombineRectangles.restype = None

            dpy = x11.XOpenDisplay(None)
            if not dpy:
                raise RuntimeError("XOpenDisplay failed")
            xa, xb, xc, xd = ci(), ci(), ci(), ci()
            if not xext.XShapeQueryExtension(dpy, ct.byref(xa), ct.byref(xb),
                                             ct.byref(xc), ct.byref(xd)):
                raise RuntimeError("XShape extension unavailable")
            screen = x11.XDefaultScreen(dpy)
            root = x11.XRootWindow(dpy, screen)
            sw = max(1, int(x11.XDisplayWidth(dpy, screen)))
            sh = max(1, int(x11.XDisplayHeight(dpy, screen)))
            has_comp = False
            try:
                cm_atom = x11.XInternAtom(
                    dpy, f"_NET_WM_CM_S{screen}".encode(), 0)
                has_comp = bool(cm_atom and x11.XGetSelectionOwner(dpy, cm_atom))
            except Exception:
                has_comp = False
            vi = XVisualInfo()
            has_argb = False
            try:
                has_argb = bool(x11.XMatchVisualInfo(dpy, screen, 32, 4,
                                                     ct.byref(vi)))
            except Exception:
                has_argb = False
            use_argb = bool(has_comp and has_argb)
            default_depth = int(x11.XDefaultDepth(dpy, screen))
            default_visual = x11.XDefaultVisual(dpy, screen)
            if not use_argb and default_depth not in (24, 32):
                raise RuntimeError(f"unsupported depth {default_depth}")
            attr = XSetWindowAttributes()
            if use_argb:
                cmap = int(x11.XCreateColormap(dpy, root, ct.c_void_p(vi.visual), 0))
                attr.background_pixel = 0
                attr.border_pixel = 0
                attr.override_redirect = 1
                attr.colormap = cmap
                mask = ((1 << 1) | (1 << 3) | (1 << 9) | (1 << 13))
                win = int(x11.XCreateWindow(
                    dpy, root, 0, 0, sw, sh, 0, 32, 1,
                    ct.c_void_p(vi.visual), mask, ct.byref(attr)))
            else:
                attr.background_pixel = 0
                attr.override_redirect = 1
                mask = (1 << 1) | (1 << 9)
                win = int(x11.XCreateSimpleWindow(
                    dpy, root, 0, 0, sw, sh, 0, 0, 0))
                x11.XChangeWindowAttributes(dpy, win, mask, ct.byref(attr))
            if not win:
                raise RuntimeError("X window creation failed")
            try:
                from .cursor_overlay import apply_click_through
                res = apply_click_through(win, None, ctypes_mod=ct, x11=x11,
                                          xext=xext, dpy=dpy, close=False)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "shape input failed")
            except Exception as exc:
                raise RuntimeError(f"click-through unavailable: {exc}")
            # apply_click_through defines its own XRectangle class on the
            # shared libXext function object; re-bind for our own rect_t.
            xext.XShapeCombineRectangles.argtypes = [
                vp, ul, ci, ci, ci, ct.POINTER(rect_t), ci, ci, ci]
            try:
                def atom(name):
                    return int(x11.XInternAtom(dpy, name.encode(), 0))
                def change_prop(name, values):
                    arr = (ul * len(values))(*[int(v) for v in values])
                    x11.XChangeProperty(dpy, win, atom(name), 4, 32, 0,
                                        ct.cast(arr, vp), len(values))
                change_prop("_NET_WM_STATE", [
                    atom("_NET_WM_STATE_ABOVE"),
                    atom("_NET_WM_STATE_SKIP_TASKBAR"),
                    atom("_NET_WM_STATE_SKIP_PAGER"),
                    atom("_NET_WM_STATE_STICKY"),
                ])
                change_prop("_NET_WM_WINDOW_TYPE",
                            [atom("_NET_WM_WINDOW_TYPE_NOTIFICATION")])
                change_prop("WM_HINTS", [atom("WM_HINTS"), 1, 0, 0, 0, 0, 0, 0, 0])
                x11.XStoreName(dpy, win, b"")
            except Exception:
                pass
            x11.XSelectInput(dpy, win, 0)
            gc = x11.XCreateGC(dpy, win, 0, None)
            if not gc:
                raise RuntimeError("XCreateGC failed")
            self._render_mode = "argb" if use_argb else "mask"
            self._screen = (sw, sh)
            with self._cond:
                self._cond.notify_all()

            def put_image(rgba_img):
                nonlocal ximage, ximage_buf
                w, h = rgba_img.size
                if ximage is not None:
                    try:
                        hdr = ct.cast(ximage, ct.POINTER(XImageHdr))
                        hdr.contents.data = None
                        x11.XDestroyImage(ximage)
                    except Exception:
                        pass
                    ximage = None
                nbytes = w * h * 4
                ximage_buf = (ct.c_char * nbytes)()
                depth = 32 if use_argb else int(default_depth)
                visual = ct.c_void_p(vi.visual) if use_argb else ct.c_void_p(default_visual)
                ximage = x11.XCreateImage(dpy, visual, depth, 2, 0,
                                          ct.cast(ximage_buf, vp), w, h, 32, w * 4)
                if not ximage:
                    raise RuntimeError("XCreateImage failed")
                if use_argb:
                    prem = rgba_img.convert("RGBa")
                    merged = Image.merge("RGBA", prem.split())
                    data = merged.tobytes("raw", "BGRA")
                else:
                    bgr = rgba_img.convert("RGB").tobytes("raw", "BGR")
                    out = bytearray(w * h * 4)
                    out[0::4] = bgr[0::3]
                    out[1::4] = bgr[1::3]
                    out[2::4] = bgr[2::3]
                    data = bytes(out)
                ct.memmove(ct.addressof(ximage_buf), data, len(data))
                x11.XPutImage(dpy, win, gc, ximage, 0, 0, 0, 0, w, h)

            def apply_mask(rgba_img):
                if use_argb:
                    return
                from .cursor_overlay import image_mask_rects
                rects = image_mask_rects(rgba_img, alpha_threshold=24)
                if rects:
                    arr = (rect_t * len(rects))(*[
                        rect_t(int(x), int(y), max(1, int(w)), max(1, int(h)))
                        for (x, y, w, h) in rects])
                    xext.XShapeCombineRectangles(
                        dpy, win, 0, 0, 0, arr, len(rects), 0, 0)
                else:
                    xext.XShapeCombineRectangles(
                        dpy, win, 0, 0, 0, None, 0, 0, 0)

            mapped = False
            while not self._stop.is_set():
                with self._cond:
                    while not self._dirty and not self._stop.is_set():
                        wait_s = 0.5
                        if self._expires is not None:
                            rem = self._expires - time.monotonic()
                            if rem <= 0:
                                self._text = ""
                                self._expires = None
                                self._timeout = None
                                self._dirty = True
                                break
                            wait_s = min(wait_s, max(0.02, rem))
                        self._cond.wait(wait_s)
                    if self._stop.is_set():
                        break
                    self._dirty = False
                    text = self._text
                    x, y = self._x, self._y
                    font_size = self._font_size
                    bg, fg = self._bg, self._fg
                    anns = list(self._annotations)
                try:
                    img, layout = render_guidance_rgba(
                        sw, sh, text=text, x=x, y=y, font_size=font_size,
                        bg=bg, fg=fg, annotations=anns)
                    visible = bool(text.strip() or anns)
                    if not visible:
                        if mapped:
                            x11.XUnmapWindow(dpy, win)
                            x11.XFlush(dpy)
                            mapped = False
                        self._visible = False
                        continue
                    if not mapped:
                        x11.XMapRaised(dpy, win)
                        mapped = True
                    put_image(img)
                    apply_mask(img)
                    x11.XFlush(dpy)
                    self._visible = True
                    self._last_layout = layout
                    with self._cond:
                        self._cond.notify_all()
                except Exception as exc:
                    self._error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            with self._cond:
                self._cond.notify_all()
        finally:
            try:
                if ximage is not None and x11 is not None:
                    hdr = ct.cast(ximage, ct.POINTER(XImageHdr))
                    hdr.contents.data = None
                    x11.XDestroyImage(ximage)
            except Exception:
                pass
            try:
                if gc and dpy and x11:
                    x11.XFreeGC(dpy, gc)
                if win and dpy and x11:
                    x11.XDestroyWindow(dpy, win)
                if cmap and dpy and x11:
                    x11.XFreeColormap(dpy, cmap)
                if dpy and x11:
                    x11.XCloseDisplay(dpy)
            except Exception:
                pass
            with self._cond:
                self._started = False
                self._cond.notify_all()
