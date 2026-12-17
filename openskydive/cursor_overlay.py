"""Stateful, system-wide cursor overlay (Freefall-style companion cursor).

Pure state machine + headless renderer + optional X11/Tk overlay.  The
overlay cursor is OpenSkydive's own independent cursor by default: the OS
pointer is sampled once at startup only to place it initially, then it
moves only when actions carry target coordinates (``track_pointer=True`` or
``OPENSKYDIVE_CURSOR_TRACK_POINTER=1`` opts into legacy follow-pointer mode).
Pillow renders the anti-aliased RGBA bitmap (coral droplet, rings, glyphs,
capsule) and X11 either composites it in a 32-bit ARGB window or clips it
with a tight alpha-derived 1-bit XShape mask.

Visual/flight constants and the state vocabulary are ported from the
MIT-licensed Freefall project (Copyright (c) 2026 Freefall contributors;
https://github.com/walidboulanouar/freefall), reimplemented for
OpenSkydive's stdlib-only X11 stack.  No Freefall assets are copied.

Platform notes:
- X11 (``DISPLAY``): borderless override-redirect topmost X11 window pushed
  from the Pillow RGBA bitmap.  Click-through is enforced with the X11 Shape
  extension (empty ``ShapeInput`` region).  If click-through cannot be
  installed the overlay refuses to show itself and the factory falls back
  to headless, so it can never block desktop clicks.
- Wayland (``WAYLAND_DISPLAY``): a process cannot position a global
  overlay; auto-selection degrades to the headless renderer (state events
  are still recorded for in-app/Web UI consumption).
- Headless / tests / ``--no-cursor-overlay`` / env disable: headless
  renderer records frames only.
"""
from __future__ import annotations

import base64
import io
import math
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from typing import Any

try:  # Pillow renders the anti-aliased RGBA cursor bitmap.
    from PIL import Image, ImageDraw, ImageFont
    _PIL_AVAILABLE = True
except Exception:  # pragma: no cover - only used without Pillow
    Image = ImageDraw = ImageFont = None
    _PIL_AVAILABLE = False

try:  # pragma: no cover - import always succeeds in package context
    from .frames import BackendUnavailable
except Exception:  # pragma: no cover
    class BackendUnavailable(RuntimeError):
        pass

try:
    from .redact import redact as _redact
except Exception:  # pragma: no cover
    def _redact(text: str, extra=()) -> str:
        return str(text)


# ---------------------------------------------------------------------------
# States, palette, pure helpers
# ---------------------------------------------------------------------------

class CursorState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    PAUSED = "paused"
    ERROR = "error"
    DONE = "done"

    # Freefall's protocol has a "waiting" label; treated as paused.
    WAITING = "paused"

    def __str__(self) -> str:  # nice in logs/tests
        return self.value


# Palette sampled from Freefall Theme.Palette (canopy/hold/cutaway/landed)
# and adapted to the requested state colors.
STATE_STYLES: dict[CursorState, dict[str, str]] = {
    CursorState.IDLE: {
        "color": "#FF6233", "hi": "#FF8F61", "deep": "#E34A1C",
        "icon": "drop", "label": "Idle",
    },
    CursorState.LISTENING: {
        "color": "#FF6233", "hi": "#FF8F61", "deep": "#E34A1C",
        "icon": "mic", "label": "Listening",
    },
    CursorState.THINKING: {
        "color": "#F25A3C", "hi": "#FF8A6B", "deep": "#D63F22",
        "icon": "dots", "label": "Thinking",
    },
    CursorState.WORKING: {
        "color": "#E34A1C", "hi": "#FF7A4D", "deep": "#C23A13",
        "icon": "target", "label": "Working",
    },
    CursorState.PAUSED: {
        "color": "#F2A600", "hi": "#FFC44D", "deep": "#D48A00",
        "icon": "pause", "label": "Paused",
    },
    CursorState.ERROR: {
        "color": "#E3365A", "hi": "#FF5577", "deep": "#B82443",
        "icon": "alert", "label": "Error",
    },
    CursorState.DONE: {
        "color": "#1FA971", "hi": "#38C98B", "deep": "#15845A",
        "icon": "check", "label": "Done",
    },
}

# Deterministic display precedence (highest first).
STATE_PRECEDENCE: tuple[CursorState, ...] = (
    CursorState.PAUSED,
    CursorState.ERROR,
    CursorState.LISTENING,
    CursorState.THINKING,
    CursorState.WORKING,
    CursorState.DONE,
    CursorState.IDLE,
)

MAX_MESSAGE_LEN = 48
ERROR_SHAKE_S = 0.6
DONE_TIMEOUT_S = 1.8
ERROR_TIMEOUT_S = 2.0
WORKING_TIMEOUT_S = 4.0
DEFAULT_FPS = 60

# Layout: a 96x96 base window holds the drop + listening/burst rings;
# a message capsule expands the window to the right/bottom while the drop
# tip stays pinned to the machine's own cursor coordinates.
_BASE_WIN_W = 96
_BASE_WIN_H = 96
_BODY_R = 12.5
_BODY_OFFSET = _BODY_R * math.sqrt(2.0)  # tip -> body-center offset (45 deg)
_BODY_CENTER_Y = 48.0
_HOTSPOT = (_BASE_WIN_W / 2.0 - _BODY_OFFSET,
            _BODY_CENTER_Y - _BODY_OFFSET)
_PILL_H = 28
_PILL_MAX_W = 260
_PILL_MIN_W = 84
_PILL_GAP = 22.0
_PILL_BOTTOM_PAD = 10
_PILL_FONT_SIZE = 12
_PILL_DOT_R = 3.5
_PILL_TEXT_X = 22.0
_PILL_TEXT_RIGHT_PAD = 12.0
_PILL_TEXT_MAX_W = _PILL_MAX_W - _PILL_TEXT_X - _PILL_TEXT_RIGHT_PAD
# Alpha cutoff for the 1-bit XShape fallback (ARGB compositors keep full AA).
MASK_ALPHA_THRESHOLD = 40
_DEFAULT_SUPERSAMPLE = 3

_WHITE = (255, 255, 255)
_RIM_WHITE = (255, 248, 242)
_PILL_INK = (243, 244, 247)
_PILL_BG = (21, 23, 28)


def palette_for(state: CursorState) -> tuple[str, str, str]:
    s = STATE_STYLES[_coerce_state(state)]
    return (s["color"], s["hi"], s["deep"])


def icon_for(state: CursorState) -> str:
    return STATE_STYLES[_coerce_state(state)]["icon"]


def _coerce_state(state) -> CursorState:
    if isinstance(state, CursorState):
        return state
    s = str(state or "idle").strip().lower().replace("_", "-")
    aliases = {
        "waiting": "paused", "waiting-for-you": "paused", "hold": "paused",
        "listen": "listening", "paused-by-user": "paused",
        "stopped": "paused", "stop": "paused",
        "complete": "done", "completed": "done", "finished": "done",
        "success": "done", "err": "error", "fail": "error",
    }
    s = aliases.get(s, s)
    try:
        return CursorState(s)
    except ValueError:
        return CursorState.IDLE


def sanitize_message(text, limit: int = MAX_MESSAGE_LEN) -> str:
    """Redact secrets, strip control chars, collapse whitespace, truncate."""
    try:
        s = "" if text is None else str(text)
    except Exception:
        s = ""
    try:
        s = _redact(s)
    except Exception:
        pass
    # Drop control characters (including newlines/tabs) to one space.
    s = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[: max(1, limit - 1)].rstrip() + "\u2026"
    return s


@dataclass(frozen=True)
class CursorPhase:
    """Time-derived animation parameters for one rendered frame."""
    time: float = 0.0
    scale: float = 1.0
    ring_scale: float = 1.0
    alpha: float = 1.0
    shake_x: float = 0.0
    shake_y: float = 0.0
    progress: float = 0.0
    click_pulse: float = 0.0
    tilt: float = 0.0


@dataclass(frozen=True)
class CursorFrame:
    state: CursorState = CursorState.IDLE
    visible: bool = True
    x: float = 0.0
    y: float = 0.0
    target: tuple[float, float] | None = None
    color: str = "#FF6233"
    palette: tuple[str, str, str] = ("#FF6233", "#FF8F61", "#E34A1C")
    color_hi: str = "#FF8F61"
    color_deep: str = "#E34A1C"
    level: float = 0.0
    message: str = ""
    icon: str = "drop"
    age: float = 0.0
    duration: float | None = None
    phase: CursorPhase = field(default_factory=CursorPhase)
    timestamp: float = 0.0
    trail: tuple[tuple[float, float, float, float], ...] = ()

    @property
    def ring_scale(self) -> float:
        return self.phase.ring_scale

    @property
    def alpha(self) -> float:
        return self.phase.alpha

    @property
    def scale(self) -> float:
        return self.phase.scale

    @property
    def progress(self) -> float:
        return self.phase.progress

    @property
    def tilt(self) -> float:
        return self.phase.tilt

    @property
    def click_pulse(self) -> float:
        return self.phase.click_pulse

    @property
    def shake(self) -> tuple[float, float]:
        return (self.phase.shake_x, self.phase.shake_y)


# ---------------------------------------------------------------------------
# Pure flight math (ported from Freefall Flight.swift: quadratic Bezier
# arcing up the screen, cubic easing, trail samples).
# ---------------------------------------------------------------------------

def ease_in_out_cubic(u: float) -> float:
    u = min(max(float(u), 0.0), 1.0)
    if u < 0.5:
        return 4.0 * u * u * u
    return 1.0 - ((-2.0 * u + 2.0) ** 3) / 2.0


FLIGHT_MIN_DURATION_S = 0.06
FLIGHT_MAX_DURATION_S = 0.22


def flight_duration(distance: float) -> float:
    d = float(distance)
    if math.isnan(d):
        d = 0.0
    d = max(0.0, d)
    # Snappy, still-visible glide: d/2000 clamped [0.06, 0.22] seconds.
    # Pointer actions block on wait_for_flight before firing, so keeping the
    # clamp far below the old [0.55, 1.2] envelope removes ~0.5s of latency
    # per pointer move while preserving an eased, arcing animation on screen.
    return min(max(d / 2000.0, FLIGHT_MIN_DURATION_S),
               FLIGHT_MAX_DURATION_S)


def flight_plan(start: tuple[float, float], target: tuple[float, float],
                at: float = 0.0) -> dict[str, Any]:
    sx, sy = float(start[0]), float(start[1])
    tx, ty = float(target[0]), float(target[1])
    dx, dy = tx - sx, ty - sy
    d = max(0.001, math.hypot(dx, dy))
    mx, my = (sx + tx) / 2.0, (sy + ty) / 2.0
    nx, ny = -dy / d, dx / d
    if ny > 0 or (ny == 0 and nx > 0):
        nx, ny = -nx, -ny
    lift = min(d * 0.22, 110.0)
    cx, cy = mx + nx * lift, my + ny * lift
    return {
        "start": (sx, sy), "control": (cx, cy), "target": (tx, ty),
        "duration": flight_duration(d), "start_time": float(at),
    }


def flight_point(plan: dict[str, Any], u: float) -> tuple[float, float, float]:
    """Position + tilt at linear progress ``u`` (0..1)."""
    x, y, tilt, _scale = flight_pose(plan, u)
    return (x, y, tilt)


def flight_pose(plan: dict[str, Any], u: float) -> tuple[float, float, float, float]:
    """(x, y, tilt_deg, scale) at linear progress ``u`` (0..1)."""
    u = min(max(float(u), 0.0), 1.0)
    e = ease_in_out_cubic(u)
    sx, sy = plan["start"]
    cx, cy = plan["control"]
    tx, ty = plan["target"]
    a, b, c = (1 - e) * (1 - e), 2 * (1 - e) * e, e * e
    x = a * sx + b * cx + c * tx
    y = a * sy + b * cy + c * ty
    tan_x = 2 * (1 - e) * (cx - sx) + 2 * e * (tx - cx)
    tan_y = 2 * (1 - e) * (cy - sy) + 2 * e * (ty - cy)
    angle = math.degrees(math.atan2(tan_y, tan_x)) + 135.0 if (tan_x or tan_y) else 0.0
    while angle > 180:
        angle -= 360
    while angle < -180:
        angle += 360
    w = math.sin(math.pi * u)
    tilt = max(-40.0, min(40.0, angle * w))
    scale = 1.0 + 0.12 * w
    return (x, y, tilt, scale)


# ---------------------------------------------------------------------------
# Pointer policy + ASCII text fitting + RGBA Pillow renderer / XShape mask
# ---------------------------------------------------------------------------

def _env_track_pointer(env=None) -> bool:
    """Opt-in legacy pointer-following via env (default: independent cursor)."""
    env = os.environ if env is None else env
    try:
        v = str(env.get("OPENSKYDIVE_CURSOR_TRACK_POINTER", "")).strip().lower()
    except Exception:
        return False
    return v in ("1", "true", "yes", "on", "enable", "enabled")


def should_poll_pointer(track_pointer: bool, queried_once: bool,
                        pointer_known: bool) -> bool:
    """Whether a renderer should query the OS pointer on this frame.

    Independent mode (default) queries the X pointer exactly once at
    startup only when the machine does not yet know an own-cursor position;
    afterwards the machine's own position is authoritative and moves only on
    actions.  ``track_pointer=True`` restores legacy follow-pointer mode.
    """
    if track_pointer:
        return True
    return (not queried_once) and (not pointer_known)


_TEXT_REPLACEMENTS = {
    "\u2026": "...",  # …
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2192": "->", "\u2190": "<-", "\u2194": "<->",
    "\u2022": "*", "\u00b7": "*", "\u00a0": " ",
    "\u00d7": "x", "\u00b0": "deg", "\u20ac": "EUR", "\u00a3": "GBP",
}


def ascii_fallback(text) -> str:
    """Map display text to printable ASCII without ever emitting '?'.

    Common punctuation is replaced ("…" -> "...", "—" -> "-"), accented
    letters are decomposed to their base ASCII letter, and glyphs with no
    ASCII equivalent (emoji, CJK, ...) are dropped rather than turned into
    replacement question marks.
    """
    s = "" if text is None else str(text)
    out: list[str] = []
    for ch in s:
        rep = _TEXT_REPLACEMENTS.get(ch)
        if rep is not None:
            out.append(rep)
            continue
        o = ord(ch)
        if 32 <= o <= 126:
            out.append(ch)
            continue
        if ch in ("\n", "\r", "\t", "\v", "\f"):
            out.append(" ")
            continue
        if o < 32 or o == 127:
            continue
        decomp = unicodedata.normalize("NFKD", ch)
        kept = "".join(c for c in decomp if 32 <= ord(c) <= 126)
        if kept:
            out.append(kept)
        # No ASCII equivalent: drop (never substitute '?').
    res = re.sub(r"\s+", " ", "".join(out)).strip()
    return res


def _truncate_chars_wordwise(s: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    limit = max_chars - 3
    head = s[:limit]
    space = s.rfind(" ", 0, limit + 1)
    if space > 0:
        head = s[:space]
    return head.rstrip() + "..."


def fit_message_text(text, max_px: float, measure=None,
                     max_chars: int = MAX_MESSAGE_LEN) -> str:
    """ASCII-safe, word-aware, pixel-measured message truncation.

    The result never contains '?' substitutions from non-ASCII input and
    always ends with an ASCII ``...`` marker when truncated.
    """
    measure = measure or _default_measure
    s = ascii_fallback(text)
    if not s:
        return ""
    max_px = float(max_px)
    if max_px <= 0:
        return ""
    s = _truncate_chars_wordwise(s, int(max_chars))
    try:
        if measure(s) <= max_px:
            return s
    except Exception:
        pass
    ell = "..."
    try:
        if measure(ell) > max_px:
            return ""
    except Exception:
        pass
    base = s
    while base:
        b = base.rstrip()
        if not b:
            break
        idx = b.rfind(" ")
        if idx > 0:
            cand = b[:idx].rstrip()
        else:
            cand = b[:-1].rstrip()
        trial = (cand + ell) if cand else ell
        try:
            if measure(trial) <= max_px:
                return trial
        except Exception:
            if len(trial) <= max(1, int(max_px // 7)):
                return trial
        base = cand
    return ell


@lru_cache(maxsize=32)
def _load_pill_font(size: int = _PILL_FONT_SIZE):
    if not _PIL_AVAILABLE:
        return None
    px = int(max(6, round(size)))
    for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(path, px)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=px)
    except Exception:
        try:
            return ImageFont.load_default()
        except Exception:
            return None


def _measure_with_font(font, text: str) -> float:
    if font is None:
        return float(len(text)) * 7.0
    try:
        return float(font.getlength(text))
    except Exception:
        try:
            return float(font.getsize(text)[0])
        except Exception:
            return float(len(text)) * 7.0


def _default_measure(text: str) -> float:
    return _measure_with_font(_load_pill_font(_PILL_FONT_SIZE), text)


def _parse_hex(color) -> tuple[int, int, int]:
    try:
        h = str(color).strip().lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) != 6:
            raise ValueError
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except Exception:
        return (255, 98, 51)


def _mix_rgb(a, b, t: float) -> tuple[int, int, int]:
    t = min(1.0, max(0.0, float(t)))
    return (int(round(a[0] + (b[0] - a[0]) * t)),
            int(round(a[1] + (b[1] - a[1]) * t)),
            int(round(a[2] + (b[2] - a[2]) * t)))


def _rgba(rgb, alpha: float = 255) -> tuple[int, int, int, int]:
    a = max(0, min(255, int(round(alpha))))
    return (int(rgb[0]), int(rgb[1]), int(rgb[2]), a)


def layout_cursor_frame(frame: CursorFrame, measure=None,
                        hotspot_y: float | None = None) -> dict[str, Any]:
    """Pure window/pill layout for one frame.

    Returns width/height, the local tip/hotspot, body center, and optional
    capsule layout with word/width-fitted ASCII text.
    """
    measure = measure or _default_measure
    tip_y = float(_HOTSPOT[1] if hotspot_y is None else hotspot_y)
    body_cy = tip_y + _BODY_OFFSET
    raw = frame.message or ""
    text = fit_message_text(raw, _PILL_TEXT_MAX_W, measure) if raw.strip() else ""
    if raw.strip() and not text:
        text = "..."
    pill = None
    if text:
        text_w = float(measure(text))
        pill_w = int(math.ceil(min(
            _PILL_MAX_W,
            max(_PILL_MIN_W, _PILL_TEXT_X + text_w + _PILL_TEXT_RIGHT_PAD))))
        avail = pill_w - _PILL_TEXT_X - _PILL_TEXT_RIGHT_PAD
        if text_w > avail:
            text = fit_message_text(text, avail, measure)
            text_w = float(measure(text))
        width = max(_BASE_WIN_W, pill_w + 16)
        pill_y = int(round(body_cy + _PILL_GAP))
        height = max(_BASE_WIN_H, pill_y + _PILL_H + _PILL_BOTTOM_PAD)
        pill_x = int(round((width - pill_w) / 2.0))
        pill = {
            "x": pill_x, "y": pill_y, "w": pill_w, "h": _PILL_H,
            "radius": _PILL_H / 2.0,
            "dot_x": pill_x + 14.0, "dot_y": pill_y + _PILL_H / 2.0,
            "dot_r": _PILL_DOT_R,
            "text_x": pill_x + _PILL_TEXT_X,
            "text_y": pill_y + _PILL_H / 2.0,
            "text": text, "text_w": text_w,
        }
    else:
        width, height = _BASE_WIN_W, _BASE_WIN_H
    body_cx = width / 2.0
    tip_x = body_cx - _BODY_OFFSET
    return {
        "width": int(width), "height": int(height),
        "tip_x": float(tip_x), "tip_y": float(tip_y),
        "body_cx": float(body_cx), "body_cy": float(body_cy),
        "message": text, "pill": pill,
    }


def _drop_points(cx: float, cy: float, r: float, tilt_deg: float = 0.0,
                 n_arc: int = 28) -> list[tuple[float, float]]:
    """Teardrop silhouette: tangent tip up-left + rounded body (Freefall)."""
    ang = math.radians(float(tilt_deg))
    ca, sa = math.cos(ang), math.sin(ang)

    def tf(x, y):
        return (cx + x * ca - y * sa, cy + x * sa + y * ca)

    pts = [tf(-math.sqrt(2.0) * r, -math.sqrt(2.0) * r)]
    a0, a1 = math.radians(-75.0), math.radians(165.0)
    for i in range(n_arc + 1):
        a = a0 + (a1 - a0) * i / n_arc
        pts.append(tf(r * math.cos(a), r * math.sin(a)))
    return pts


def _ellipse_points(cx: float, cy: float, rx: float, ry: float,
                    rotation_deg: float = 0.0,
                    n: int = 24) -> list[tuple[float, float]]:
    ang = math.radians(float(rotation_deg))
    ca, sa = math.cos(ang), math.sin(ang)
    pts = []
    for i in range(n):
        a = 2.0 * math.pi * i / n
        x, y = rx * math.cos(a), ry * math.sin(a)
        pts.append((cx + x * ca - y * sa, cy + x * sa + y * ca))
    return pts


def render_cursor_image(frame: CursorFrame, layout: dict[str, Any],
                        origin_x: float = 0.0, origin_y: float = 0.0,
                        root_x: float | None = None,
                        root_y: float | None = None,
                        supersample: int = _DEFAULT_SUPERSAMPLE):
    """Render one anti-aliased RGBA frame with Pillow (transparent corners).

    Only the painted drop, effects, glyphs and optional capsule have alpha;
    every other pixel is (0, 0, 0, 0) -- there is no opaque backdrop.
    """
    if not _PIL_AVAILABLE:
        raise RuntimeError("Pillow (PIL) is required for cursor rendering")
    ss = max(1, int(supersample or 1))
    width = int(layout["width"])
    height = int(layout["height"])
    W, H = width * ss, height * ss
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def S(v):
        return float(v) * ss

    def box(cx, cy, r):
        return [S(cx - r), S(cy - r), S(cx + r), S(cy + r)]

    def ellipse_ring(cx, cy, r, color, alpha, line_w):
        if r <= 0.2 or alpha <= 2:
            return
        draw.ellipse(box(cx, cy, r), outline=_rgba(color, alpha),
                     width=max(1, int(round(line_w * ss))))

    def fill_circle(cx, cy, r, color, alpha=255):
        if r <= 0.05 or alpha <= 0:
            return
        draw.ellipse(box(cx, cy, r), fill=_rgba(color, alpha))

    def poly(points, fill, alpha=255):
        draw.polygon([(S(x), S(y)) for (x, y) in points],
                     fill=_rgba(fill, alpha))

    def round_line(points, color, width, alpha=255):
        if not points:
            return
        w = max(1, int(round(width * ss)))
        pts = [(S(x), S(y)) for (x, y) in points]
        draw.line(pts, fill=_rgba(color, alpha), width=w, joint="curve")
        rr = w / 2.0
        for px, py in pts:
            draw.ellipse([px - rr, py - rr, px + rr, py + rr],
                         fill=_rgba(color, alpha))

    state = frame.state
    base_color = _parse_hex(frame.color)
    try:
        _pal_hi = frame.palette[1]
        _pal_deep = frame.palette[2]
    except Exception:
        _pal_hi, _pal_deep = frame.color_hi, frame.color_deep
    hi = _parse_hex(_pal_hi)
    deep = _parse_hex(_pal_deep)
    time_s = float(frame.phase.time)
    level = min(1.0, max(0.0, float(frame.level)))
    if state == CursorState.LISTENING:
        # Keep Freefall's coral body; rings communicate listening.
        base_color = _parse_hex("#FF6233") if frame.color == "#FF6233" else base_color
        hi = _parse_hex(_pal_hi)
    if state == CursorState.THINKING:
        pulse = min(0.22, max(0.0, (1.0 - float(frame.phase.alpha)) * 1.1))
        base_color = _mix_rgb(base_color, hi, pulse)

    # Root-coordinate tip -> window-local tip (+ horizontal error shake).
    fx = float(frame.x if root_x is None else root_x)
    fy = float(frame.y if root_y is None else root_y)
    lx = fx - float(origin_x) + float(frame.phase.shake_x)
    ly = fy - float(origin_y) + float(frame.phase.shake_y)
    sc = float(frame.scale) if float(frame.scale) > 0.1 else 1.0
    r_eff = _BODY_R * sc
    cx = lx + _BODY_OFFSET * sc
    cy = ly + _BODY_OFFSET * sc
    tilt = float(frame.phase.tilt)

    # --- Background effects (under the drop) --------------------------
    # Soft state glow: low alpha is excluded by the 1-bit mask fallback.
    fill_circle(cx, cy, r_eff + 5.0, base_color, 34)

    if state == CursorState.LISTENING:
        for i in range(3):
            p = ((time_s / 1.6) + i / 3.0) % 1.0
            rad = min(33.0, (13.0 + 17.0 * p) * (0.85 + 0.22 * level))
            # Stay opaque while expanding/thinning so the 1-bit XShape
            # fallback stays continuous; rings fade out over the last ~8%.
            alpha = int(255.0 * (1.0 - p ** 3)
                        * (0.92 + 0.08 * (1.0 - i / 2.0)))
            if alpha > 6:
                col = hi if i == 0 else base_color
                lw = ((2.8 - 0.45 * i) * (0.88 + 0.22 * level)
                      * (1.0 - 0.32 * p))
                ellipse_ring(cx, cy, rad, col, alpha, lw)

    if state == CursorState.PAUSED:
        ellipse_ring(cx, cy, 20.0 * sc, hi, 170.0, 2.2 * sc)
        ellipse_ring(cx, cy, 20.0 * sc + 1.8, base_color, 90.0, 1.4)

    if state == CursorState.ERROR:
        rs = float(frame.phase.ring_scale)
        prog = min(1.0, max(0.0, float(frame.phase.progress)))
        rr = 15.0 + 4.6 * max(0.0, min(1.0, (rs - 1.0) / 0.18))
        ellipse_ring(cx, cy, rr * min(1.15, max(0.6, sc)) + 1.8,
                     hi, int(190.0 * ((1.0 - prog) ** 0.7)), 2.0)
        ellipse_ring(cx, cy, rr * min(1.15, max(0.6, sc)), hi,
                     int(220.0 * ((1.0 - prog) ** 0.5)), 2.4)

    if state == CursorState.DONE:
        age = max(0.0, float(frame.age))
        k = min(1.0, age / 0.55)
        if k < 1.0:
            rr = min(30.0, 13.0 * float(frame.ring_scale) + 14.0 * k)
            ellipse_ring(cx, cy, rr, hi, int(235.0 * ((1.0 - k) ** 1.05)),
                         2.6)
            if age > 0.05:
                k2 = min(1.0, (age - 0.05) / 0.55)
                if k2 < 1.0:
                    ellipse_ring(cx, cy, 11.0 + 13.0 * k2, base_color,
                                 int(180.0 * (1.0 - k2)), 1.6)

    if state == CursorState.WORKING:
        # Flight trail dots behind the drop (alpha fades toward the tail).
        for (tx, ty, diam, alpha) in frame.trail:
            txl, tyl = float(tx) - float(origin_x), float(ty) - float(origin_y)
            if txl < -8 or txl > width + 8 or tyl < -8 or tyl > height + 8:
                continue
            rr = max(0.55, float(diam) / 2.0)
            a = int(255.0 * min(1.0, max(0.0, float(alpha)) * 1.75))
            col = _mix_rgb(deep, base_color, min(1.0, float(alpha) / 0.45))
            fill_circle(txl, tyl, rr, col, max(0, a))
        # Target reticle (visible once target enters the overlay window).
        if frame.target is not None:
            rxl = float(frame.target[0]) - float(origin_x)
            ryl = float(frame.target[1]) - float(origin_y)
            if (-18 <= rxl <= width + 18) and (-18 <= ryl <= height + 18):
                ellipse_ring(rxl, ryl, 13.0, hi, 215.0, 2.0)
                ellipse_ring(rxl, ryl, 15.0, base_color, 110.0, 1.2)
        # Landing / click ripple expands from the body center on arrival.
        pulse = min(1.0, max(0.0, float(frame.click_pulse)))
        if pulse > 0.0:
            rr = min(31.0, 12.0 + 19.0 * (1.0 - pulse))
            ellipse_ring(cx, cy, rr, hi,
                         int(235.0 * (0.30 + 0.70 * pulse)),
                         2.2 + 1.1 * pulse)
            if pulse > 0.55:
                ellipse_ring(cx, cy, rr * 0.62, _WHITE,
                             int(190.0 * (pulse - 0.55) / 0.45), 1.6)

    # --- Drop body: white/deep rim, coral gradient, highlight ----------
    tilt_shift = math.radians(tilt)

    def _shift(dx, dy):
        ca, sa = math.cos(tilt_shift), math.sin(tilt_shift)
        return (dx * ca - dy * sa, dx * sa + dy * ca)

    poly(_drop_points(cx, cy, r_eff + 2.1, tilt), deep, 255)
    poly(_drop_points(cx, cy, r_eff + 1.35, tilt), _RIM_WHITE, 255)
    poly(_drop_points(cx, cy, r_eff, tilt), deep, 255)
    dx0, dy0 = _shift(-0.55, -0.55)
    poly(_drop_points(cx + dx0, cy + dy0, r_eff - 1.0, tilt),
         base_color, 255)
    g1x, g1y = _shift(-1.1, -1.1)
    poly(_drop_points(cx + g1x, cy + g1y, r_eff * 0.82, tilt),
         _mix_rgb(base_color, hi, 0.30), 255)
    g2x, g2y = _shift(-1.7, -1.7)
    poly(_drop_points(cx + g2x, cy + g2y, r_eff * 0.63, tilt),
         _mix_rgb(base_color, hi, 0.58), 255)
    g3x, g3y = _shift(-2.3, -2.3)
    poly(_drop_points(cx + g3x, cy + g3y, r_eff * 0.42, tilt),
         _mix_rgb(base_color, hi, 0.84), 255)
    # Glossy highlight streak (Freefall 9x6 ellipse, top-left).
    glx, gly = _shift(-5.1, -5.2)
    draw.polygon([(S(x), S(y)) for (x, y) in _ellipse_points(
        cx + glx, cy + gly, 3.5 * sc, 2.0 * sc, tilt + 45.0)],
        fill=_rgba(_WHITE, 236))
    gdx, gdy = _shift(-6.3, -6.5)
    fill_circle(cx + gdx, cy + gdy, 1.15 * sc, _WHITE, 245)

    # --- Centered state glyphs (on top of body) -----------------------
    def gp(dx, dy):
        return (cx + dx * sc, cy + dy * sc)

    if state == CursorState.DONE:
        round_line([gp(-5.2, 0.3), gp(-1.5, 4.0), gp(5.6, -4.0)],
                   _WHITE, 3.0 * sc)
    elif state == CursorState.ERROR:
        round_line([gp(0.0, -6.3), gp(0.0, 0.4)], _WHITE, 3.2 * sc)
        fill_circle(*gp(0.0, 5.0), 2.0 * sc, _WHITE, 255)
    elif state == CursorState.PAUSED:
        for sign in (-1.0, 1.0):
            x0 = cx + sign * 4.4 * sc - 2.3 * sc
            x1 = cx + sign * 4.4 * sc + 2.3 * sc
            draw.rounded_rectangle(
                [S(x0), S(cy - 7.2 * sc), S(x1), S(cy + 7.2 * sc)],
                radius=S(1.8 * sc), fill=_rgba(_WHITE, 255))
    elif state == CursorState.THINKING:
        age = max(0.0, float(frame.age))
        for i, off in enumerate((-7.0, 0.0, 7.0)):
            wave = 0.5 + 0.5 * math.sin(
                2.0 * math.pi * 1.6 * age - i * 1.15)
            rr = (1.65 + 1.15 * wave) * sc
            fill_circle(*gp(off, 0.0), rr, _WHITE, 240)

    # --- Message capsule (rounded, padded, measured ASCII text) -------
    pill = layout.get("pill")
    if pill:
        px, py, pw, ph = pill["x"], pill["y"], pill["w"], pill["h"]
        rad = ph / 2.0
        draw.rounded_rectangle(
            [S(px), S(py), S(px + pw), S(py + ph)], radius=S(rad),
            fill=_rgba(base_color, 255))
        inset = 2.0
        draw.rounded_rectangle(
            [S(px + inset), S(py + inset), S(px + pw - inset),
             S(py + ph - inset)], radius=S(rad - inset),
            fill=_rgba(_PILL_BG, 246))
        dot_alpha = 255.0
        if state == CursorState.LISTENING:
            dot_alpha = 175.0 + 80.0 * (0.5 + 0.5 * math.cos(
                2.0 * math.pi * time_s / 1.2))
        fill_circle(pill["dot_x"], pill["dot_y"], pill["dot_r"], hi,
                    dot_alpha)
        text = pill.get("text") or ""
        if text:
            font = _load_pill_font(_PILL_FONT_SIZE * ss)
            tx, ty = S(pill["text_x"]), S(pill["text_y"])
            try:
                draw.text((tx, ty), text, font=font,
                          fill=_rgba(_PILL_INK, 255), anchor="lm")
            except Exception:
                try:
                    bbox = draw.textbbox((0, 0), text, font=font)
                    th = bbox[3] - bbox[1]
                    draw.text((tx, ty - th / 2.0 - bbox[1]), text,
                              font=font, fill=_rgba(_PILL_INK, 255))
                except Exception:
                    pass

    if ss > 1:
        img = img.resize((width, height), Image.LANCZOS)
    return img


def image_mask_rects(img, alpha_threshold: int = MASK_ALPHA_THRESHOLD
                     ) -> list[tuple[int, int, int, int]]:
    """Row-run rects for pixels with alpha > threshold (1-bit XShape)."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    w, h = img.size
    alpha = img.getchannel("A").tobytes()
    rects: list[tuple[int, int, int, int]] = []
    thr = int(alpha_threshold)
    for y in range(h):
        row = alpha[y * w:(y + 1) * w]
        x = 0
        while x < w:
            while x < w and row[x] <= thr:
                x += 1
            if x >= w:
                break
            start = x
            while x < w and row[x] > thr:
                x += 1
            rects.append((start, y, x - start, 1))
    return rects


def mask_rects_bbox(rects):
    if not rects:
        return None
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return (x0, y0, x1 - x0, y1 - y0)


def mask_rects_area(rects) -> int:
    return sum(int(r[2]) * int(r[3]) for r in rects)


def mask_rects_contains(rects, x: int, y: int) -> bool:
    for (rx, ry, rw, rh) in rects:
        if rx <= x < rx + rw and ry <= y < ry + rh:
            return True
    return False


def image_to_argb_bytes(img) -> bytes:
    """Premultiplied ARGB pixels in X11 little-endian byte order (BGRA)."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    prem = img.convert("RGBa")
    merged = Image.merge("RGBA", prem.split())
    return merged.tobytes("raw", "BGRA")


def image_to_rgb24_bytes(img) -> bytes:
    """Depth-24 ZPixmap bytes (B, G, R, 0 per pixel on little-endian)."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    bgr = img.convert("RGB").tobytes("raw", "BGR")
    n = len(bgr) // 3
    out = bytearray(n * 4)
    out[0::4] = bgr[0::3]
    out[1::4] = bgr[1::3]
    out[2::4] = bgr[2::3]
    # Alpha/X byte already zero.
    return bytes(out)


# ---------------------------------------------------------------------------
# Event mapping
# ---------------------------------------------------------------------------

_ERROR_EVENTS = {
    "action-failed": "Action failed",
    "blocked": "Blocked",
    "denied-risky": "Needs approval",
    "guide-refused": "Guide mode only",
    "provider-error": "Provider error",
    "provider-timeout": "Provider timeout",
    "deadline": "Time limit",
    "repeat-limit": "Too many repeats",
    "usage-limit": "Usage limit",
    "no-frame": "No screen frame",
    "verify-error": "Verifier error",
    "unverified": "Not verified",
    "error": "Something went wrong",
}

_NEGATIVE_VERIFY = ("not verified", "unverified", "rejected", "failed",
                    "error", "invalid")


def state_from_session_event(kind: str, text: str = "", args=None,
                             ) -> CursorState | None:
    """Map a session event name/text/args to a cursor state (pure).

    Returns ``None`` for events that should not change the cursor (e.g.
    unrelated log events).  Session states passed as event kind are also
    recognized (idle/running/paused-by-user/stopped/...).
    """
    k = str(kind or "").strip().lower().replace("_", "-")
    t = str(text or "").strip().lower()
    if not k:
        return None
    if k in ("instruction", "perceived", "perceive", "plan", "planning",
             "thinking", "steer", "steered"):
        return CursorState.THINKING
    if k in ("preparing", "action", "working", "executed", "executing",
             "overlay", "speak", "dry-run"):
        return CursorState.WORKING
    if k in ("planner-done", "done", "complete", "completed", "finished"):
        if any(neg in t for neg in _NEGATIVE_VERIFY):
            return CursorState.ERROR
        return CursorState.DONE
    if k == "verify":
        if any(neg in t for neg in _NEGATIVE_VERIFY):
            return CursorState.ERROR
        if "verified" in t or "accepted" in t or "ok" in t:
            return CursorState.DONE
        return CursorState.THINKING
    if k in _ERROR_EVENTS:
        return CursorState.ERROR
    if k in ("stopped", "takeover", "paused", "pause", "paused-by-user",
             "stopped-by-user", "stopped_by", "stopped-by"):
        return CursorState.PAUSED
    if k in ("listening", "listen"):
        return CursorState.LISTENING
    if k in ("idle", "ready"):
        return CursorState.IDLE
    if k in ("running", "active", "started", "start"):
        return CursorState.THINKING
    if k in ("stopped-by-stop", "stopped-by-takeover"):
        return CursorState.PAUSED
    if k in ("stopped_by=paused", "stopped-by=paused"):
        return CursorState.PAUSED
    if k in ("stopped_by=stop", "stopped-by=stop"):
        return CursorState.PAUSED
    return None


def _extract_coords(args) -> tuple[float, float] | None:
    if args is None:
        return None
    data = getattr(args, "args", args)
    if isinstance(data, (tuple, list)) and len(data) >= 2:
        x, y = data[0], data[1]
        if isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                and not isinstance(x, bool) and not isinstance(y, bool):
            return (float(x), float(y))
        return None
    if isinstance(data, dict):
        for xk, yk in (("x", "y"), ("x1", "y1")):
            x, y = data.get(xk), data.get(yk)
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                    and not isinstance(x, bool) and not isinstance(y, bool):
                return (float(x), float(y))
    return None


def _coords_from_text(text: str) -> tuple[float, float] | None:
    s = str(text or "")
    mx = re.search(r"(?:^|[^A-Za-z0-9_])x\s*[=:]\s*(-?\d+(?:\.\d+)?)", s)
    my = re.search(r"(?:^|[^A-Za-z0-9_])y\s*[=:]\s*(-?\d+(?:\.\d+)?)", s)
    if mx and my:
        return (float(mx.group(1)), float(my.group(1)))
    return None


def _extract_action_kind(args, text: str = "", fallback: str = "action") -> str:
    if isinstance(args, dict) and isinstance(args.get("kind"), str):
        return args["kind"]
    ak = getattr(args, "kind", None)
    if isinstance(ak, str) and ak:
        return ak
    if isinstance(args, (tuple, list)) and args and isinstance(args[0], str):
        return args[0]
    m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_-]*)", str(text or ""))
    if m:
        return m.group(1).lower()
    return fallback


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

class CursorStateMachine:
    """Thread-safe cursor state machine with deterministic precedence.

    Precedence: paused > error > listening > thinking > working > done > idle.
    ``set_listening(True)`` and explicit note_* calls clear conflicting
    transient states so user/agent intent transitions are intuitive:
    speaking overrides idle/thinking; a new action/plan clears errors/done.
    """

    def __init__(self, *,
                 done_timeout: float = DONE_TIMEOUT_S,
                 error_timeout: float = ERROR_TIMEOUT_S,
                 working_timeout: float = WORKING_TIMEOUT_S,
                 error_shake: float = ERROR_SHAKE_S):
        self.done_timeout = max(0.05, float(done_timeout))
        self.error_timeout = max(0.05, float(error_timeout))
        self.working_timeout = max(0.05, float(working_timeout))
        self.error_shake = max(0.0, float(error_shake))
        self._lock = threading.RLock()

        self._session_state = "idle"
        self._listening_active = False
        self._voice_level = 0.0
        self._paused = False
        self._paused_message = "Paused"
        self._error = False
        self._error_message = ""
        self._error_started = 0.0
        self._error_until = 0.0
        self._done = False
        self._done_message = ""
        self._done_until = 0.0
        self._thinking = False
        self._working = False
        self._working_kind = ""
        self._working_label = ""
        self._working_target: tuple[float, float] | None = None
        self._working_until = 0.0
        self._working_fallback = CursorState.IDLE
        self._click_time: float | None = None
        self._pointer: tuple[float, float] = (0.0, 0.0)
        self._pointer_known = False
        self._flight: dict[str, Any] | None = None
        self._flight_started = 0.0
        self._current_state = CursorState.IDLE
        self._state_since = time.monotonic()
        self._last_now = self._state_since
        self._frame = self._build_frame(self._last_now)
        self._transition_log: list[tuple[float, CursorState, CursorState]] = []

    # -- introspection -------------------------------------------------
    @property
    def state(self) -> CursorState:
        with self._lock:
            return self._current_state

    @property
    def frame(self) -> CursorFrame:
        with self._lock:
            return self._frame

    @property
    def transitions(self) -> list[tuple[float, CursorState, CursorState]]:
        with self._lock:
            return list(self._transition_log)

    @property
    def pointer(self) -> tuple[float, float]:
        with self._lock:
            return self._pointer

    @property
    def pointer_known(self) -> bool:
        with self._lock:
            return bool(self._pointer_known)

    def snapshot(self) -> CursorFrame:
        with self._lock:
            return self._frame

    # -- inputs --------------------------------------------------------
    def set_pointer(self, x, y) -> None:
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return
        with self._lock:
            self._pointer = (fx, fy)
            self._pointer_known = True

    def set_voice_level(self, level) -> float:
        try:
            lv = float(level)
        except (TypeError, ValueError):
            lv = 0.0
        if not math.isfinite(lv):
            lv = 0.0
        lv = min(1.0, max(0.0, lv))
        with self._lock:
            self._voice_level = lv
        return lv

    def set_listening(self, active: bool, level=None) -> CursorFrame:
        with self._lock:
            active = bool(active)
            self._listening_active = active
            if level is not None:
                self.set_voice_level(level)
            if active:
                # A fresh utterance dismisses stale pause/error/done.
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
            elif level is None:
                self._voice_level = 0.0
            return self._tick_locked(None)

    def set_session_state(self, state: str) -> CursorFrame:
        key = str(state or "").strip().lower().replace("_", "-")
        with self._lock:
            self._session_state = key
            if key in ("idle", "ready", "stopped-idle"):
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
                self._thinking = False
                self._working = False
                self._flight = None
            elif key in ("running", "active", "started"):
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._done = False
                self._working = False
                self._flight = None
                self._thinking = True
            elif key in ("paused-by-user", "paused", "stopped",
                         "stopped-by-stop", "takeover"):
                self._paused = True
                self._paused_message = "Paused"
                self._error = False
                self._done = False
                self._thinking = False
                self._working = False
                self._flight = None
                self._listening_active = False
            elif key in ("listening", "listen"):
                self._paused = False
                self._error = False
                self._done = False
                self._listening_active = True
            elif key in ("thinking",):
                self._paused = False
                self._error = False
                self._done = False
                self._working = False
                self._thinking = True
            elif key in ("working",):
                self._paused = False
                self._error = False
                self._done = False
                self._thinking = False
                self._working = True
                self._working_until = (time.monotonic() + self.working_timeout)
            elif key in ("done", "completed", "complete"):
                self._paused = False
                self._error = False
                self._thinking = False
                self._working = False
                self._done = True
                self._done_message = "Done"
                self._done_until = time.monotonic() + self.done_timeout
            return self._tick_locked(None)

    def note_idle(self) -> CursorFrame:
        with self._lock:
            self._paused = False
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._thinking = False
            self._working = False
            self._flight = None
            self._listening_active = False
            self._session_state = "idle"
            return self._tick_locked(None)

    def note_thinking(self, text: str = "") -> CursorFrame:
        with self._lock:
            self._paused = False
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._working = False
            self._flight = None
            self._thinking = True
            return self._tick_locked(None)

    def note_working(self, target=None, kind: str = "action",
                     text: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_working_locked(target, kind, text, now)
            return self._tick_locked(now)

    def note_paused(self, text: str = "") -> CursorFrame:
        with self._lock:
            self._paused = True
            self._paused_message = sanitize_message(text) or "Paused"
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._thinking = False
            self._working = False
            self._flight = None
            self._listening_active = False
            return self._tick_locked(None)

    def note_error(self, message: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_error_locked(message or "Something went wrong", now)
            return self._tick_locked(now)

    def note_done(self, text: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_done_locked(text or "Done", now)
            return self._tick_locked(now)

    def note_action(self, kind: str, args=None, text: str = "") -> CursorFrame:
        """Record an action: fly to extracted target coords and emit a click
        pulse for click-like actions."""
        now = time.monotonic()
        with self._lock:
            target = _extract_coords(args)
            if target is None and isinstance(args, dict):
                target = _coords_from_text(text)
            # Clamp leniently against negative coordinates; screen clamp is
            # the renderer's job.
            if target is not None:
                target = (max(0.0, target[0]), max(0.0, target[1]))
            kind_s = str(kind or "action").strip() or "action"
            label = text or kind_s.replace("_", " ")
            self._enter_working_locked(target, kind_s, label, now)
            if any(tok in kind_s.lower() for tok in ("click", "press", "tap")):
                self._click_time = now
            return self._tick_locked(now)

    def handle_event(self, kind: str, text: str = "", args=None,
                     now: float | None = None) -> CursorFrame:
        """Feed one session event into the state machine (thread-safe)."""
        evt = str(kind or "").strip().lower().replace("_", "-")
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            state = state_from_session_event(evt, text, args)
            if state is None:
                return self._tick_locked(now)
            if state == CursorState.IDLE:
                return self.note_idle()
            if state == CursorState.LISTENING:
                return self.set_listening(True)
            if state == CursorState.PAUSED:
                return self.note_paused(text or "Paused")
            if state == CursorState.ERROR:
                default = _ERROR_EVENTS.get(evt, "Something went wrong")
                msg = sanitize_message(text) or default
                self._enter_error_locked(msg, now)
                return self._tick_locked(now)
            if state == CursorState.DONE:
                msg = sanitize_message(text) or "Done"
                self._enter_done_locked(msg, now)
                return self._tick_locked(now)
            if state == CursorState.THINKING:
                self._paused = False
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
                self._working = False
                self._flight = None
                self._thinking = True
                return self._tick_locked(now)
            if state == CursorState.WORKING:
                action_kind = _extract_action_kind(args, text, fallback=evt)
                target = _extract_coords(args)
                if target is None:
                    target = _coords_from_text(text)
                if target is not None:
                    target = (max(0.0, target[0]), max(0.0, target[1]))
                label = {"executed": action_kind, "dry-run": "Dry run",
                         "overlay": "Overlay", "speak": "Speak",
                         }.get(evt, action_kind.replace("_", " "))
                self._enter_working_locked(target, action_kind, label, now)
                if evt == "executed" and any(
                        tok in action_kind.lower()
                        for tok in ("click", "press", "tap")):
                    self._click_time = now
                if evt == "dry-run":
                    self._click_time = None
                return self._tick_locked(now)
            return self._tick_locked(now)

    def _enter_working_locked(self, target, kind: str, label: str, now: float):
        self._paused = False
        self._error = False
        self._error_message = ""
        self._done = False
        self._done_message = ""
        self._thinking = False
        self._working = True
        self._working_kind = str(kind or "action")
        self._working_label = sanitize_message(label or self._working_kind)
        self._working_until = now + self.working_timeout
        self._working_fallback = (
            CursorState.THINKING
            if self._session_state in ("running", "thinking", "active")
            else CursorState.IDLE
        )
        self._working_target = target
        if target is not None:
            tx, ty = float(target[0]), float(target[1])
            if not self._pointer_known:
                # No known own-cursor position yet: the action target is the
                # own cursor's landing position from the start.
                self._pointer = (tx, ty)
                self._pointer_known = True
            start = self._pointer
            if math.hypot(tx - start[0], ty - start[1]) <= 0.5:
                # Already at the target (e.g. post-click executed event after
                # the pre-action flight landed): keep position, no fake arc.
                self._pointer = (tx, ty)
                self._pointer_known = True
                self._flight = None
            else:
                self._flight = flight_plan(start, (tx, ty), now)
                self._flight_started = now
        else:
            self._flight = None

    def _settle_flight_locked(self, now: float) -> None:
        """Land the own cursor on the flight target once the flight ends."""
        plan = self._flight
        if plan is None:
            return
        if now >= self._flight_started + float(plan["duration"]):
            tx, ty = plan["target"]
            self._pointer = (float(tx), float(ty))
            self._pointer_known = True

    def _enter_error_locked(self, message: str, now: float):
        self._paused = False
        self._done = False
        self._done_message = ""
        self._thinking = False
        self._working = False
        self._flight = None
        self._error = True
        self._error_message = sanitize_message(message) or "Something went wrong"
        self._error_started = now
        self._error_until = now + self.error_timeout

    def _enter_done_locked(self, message: str, now: float):
        self._paused = False
        self._error = False
        self._error_message = ""
        self._thinking = False
        self._working = False
        self._flight = None
        self._done = True
        self._done_message = sanitize_message(message) or "Done"
        self._done_until = now + self.done_timeout

    # -- ticking / frame construction ---------------------------------
    def tick(self, now: float | None = None) -> CursorFrame:
        now = time.monotonic() if now is None else float(now)
        if not math.isfinite(now):
            now = time.monotonic()
        with self._lock:
            return self._tick_locked(now)

    def _tick_locked(self, now: float | None) -> CursorFrame:
        if now is None:
            now = time.monotonic()
        now = float(now)
        self._last_now = now
        # Land any completed flight so the own cursor stays at the target
        # through follow-up non-flight states.
        self._settle_flight_locked(now)
        # Auto timeouts.
        if self._error and now >= self._error_until:
            self._error = False
            self._error_message = ""
        if self._done and now >= self._done_until:
            self._done = False
            self._done_message = ""
        if self._working and now >= self._working_until:
            self._working = False
            self._flight = None
            if self._working_fallback == CursorState.THINKING:
                self._thinking = True
            self._working_fallback = CursorState.IDLE

        chosen = CursorState.IDLE
        for cand in STATE_PRECEDENCE:
            if cand == CursorState.PAUSED and self._paused:
                chosen = cand
                break
            if cand == CursorState.ERROR and self._error:
                chosen = cand
                break
            if cand == CursorState.LISTENING and self._listening_active:
                chosen = cand
                break
            if cand == CursorState.THINKING and self._thinking:
                chosen = cand
                break
            if cand == CursorState.WORKING and self._working:
                chosen = cand
                break
            if cand == CursorState.DONE and self._done:
                chosen = cand
                break
        if chosen != self._current_state:
            prev = self._current_state
            self._current_state = chosen
            self._state_since = now
            self._transition_log.append((now, prev, chosen))
            del self._transition_log[:-256]
        self._frame = self._build_frame(now)
        return self._frame

    def _build_frame(self, now: float) -> CursorFrame:
        state = self._current_state
        style = STATE_STYLES[state]
        age = max(0.0, now - self._state_since)
        duration: float | None = None
        x, y = self._pointer
        if not self._pointer_known:
            x, y = 0.0, 0.0
        target = None
        trail: tuple[tuple[float, float, float, float], ...] = ()
        phase = CursorPhase(time=now)

        if state == CursorState.IDLE:
            phase = CursorPhase(
                time=now, scale=1.0 + 0.04 * math.sin(2 * math.pi * now / 3.6),
                ring_scale=1.0, alpha=1.0)
            msg = ""
        elif state == CursorState.LISTENING:
            lv = self._voice_level
            ring = 1.0 + 0.90 * lv + 0.06 * math.sin(2 * math.pi * now * 2.2)
            phase = CursorPhase(time=now, scale=1.0, ring_scale=ring, alpha=1.0)
            msg = "Listening"
            duration = self.working_timeout if self._working else None
        elif state == CursorState.THINKING:
            a = 0.80 + 0.20 * (0.5 + 0.5 * math.sin(2 * math.pi * 1.6 * age))
            scale = 1.0 + 0.05 * math.sin(2 * math.pi * 1.1 * age)
            phase = CursorPhase(time=now, scale=scale,
                                ring_scale=1.0 + 0.12 * math.sin(
                                    2 * math.pi * 1.6 * age),
                                alpha=a, progress=min(1.0, age / 1.2))
            msg = "Thinking"
        elif state == CursorState.WORKING:
            duration = self.working_timeout
            msg = self._working_label
            progress = 0.0
            tilt = 0.0
            scale = 1.0
            if self._flight is not None:
                plan = self._flight
                fprot = min(max((now - self._flight_started)
                                / max(0.001, plan["duration"]), 0.0), 1.0)
                fx, fy, tilt, scale = flight_pose(plan, fprot)
                x, y = fx, fy
                target = plan["target"]
                progress = fprot
                # Trail samples behind the drop (ported trail shape).
                if fprot < 1.0:
                    samples = []
                    n_trail = 12
                    # Scale trail spacing with the (now short) flight so the
                    # trail still spans the glide instead of collapsing.
                    trail_step = max(
                        0.002, min(0.018, plan["duration"] / n_trail))
                    for i in range(1, n_trail + 1):
                        tt = (now - i * trail_step - self._flight_started)
                        u0 = tt / max(0.001, plan["duration"])
                        if u0 <= 0.0:
                            break
                        tx_, ty_, _, _ = flight_pose(plan, min(1.0, u0))
                        k = (i - 1) / float(n_trail - 1)
                        samples.append((tx_, ty_, 7.0 - 6.0 * k,
                                        0.45 * (1.0 - k)))
                    trail = tuple(samples)
                if now >= self._flight_started + plan["duration"]:
                    x, y = plan["target"]
                    self._pointer = (float(x), float(y))
                    self._pointer_known = True
            else:
                if self._working_target is not None:
                    target = self._working_target
                progress = min(1.0, age / max(0.05, self.working_timeout))
            pulse = 0.0
            if self._click_time is not None:
                pulse_start = self._click_time
                if self._flight is not None:
                    land_at = self._flight_started + self._flight["duration"]
                    if pulse_start < land_at:
                        pulse_start = land_at
                dt = now - pulse_start
                if 0.0 <= dt < 0.35:
                    pulse = 1.0 - (dt / 0.35)
            phase = CursorPhase(time=now, scale=scale,
                                ring_scale=1.0 + 0.25 * pulse, alpha=1.0,
                                progress=progress, click_pulse=pulse, tilt=tilt)
        elif state == CursorState.PAUSED:
            phase = CursorPhase(time=now, scale=1.0, ring_scale=1.12,
                                alpha=1.0)
            msg = self._paused_message or "Paused"
        elif state == CursorState.ERROR:
            elapsed = max(0.0, now - self._error_started)
            sx = sy = 0.0
            if self.error_shake > 0 and elapsed < self.error_shake:
                decay = 1.0 - elapsed / self.error_shake
                # Freefall: three horizontal cycles with decay; no vertical jitter.
                sx = math.sin(elapsed * 2 * math.pi * 3.0
                               / self.error_shake) * 6.0 * decay
            phase = CursorPhase(
                time=now, scale=1.0, ring_scale=1.0 + 0.18 * max(
                    0.0, 1.0 - elapsed / max(0.05, self.error_shake)),
                alpha=1.0, shake_x=sx, shake_y=sy,
                progress=min(1.0, elapsed / max(0.05, self.error_shake)))
            msg = self._error_message
            duration = self.error_timeout
        elif state == CursorState.DONE:
            ring = 1.0 + 0.35 * (1.0 - math.exp(-age * 8.0))
            bounce = 1.0 + 0.14 * math.sin(
                min(1.0, age / 0.35) * math.pi)
            phase = CursorPhase(time=now, scale=bounce, ring_scale=ring,
                                alpha=1.0, progress=min(1.0, age / 0.55))
            msg = self._done_message
            duration = self.done_timeout

        if (state == CursorState.WORKING and self._flight is None
                and self._working_target is None):
            target = None
        color = style["color"]
        return CursorFrame(
            state=state, visible=True, x=x, y=y, target=target,
            color=color, palette=(color, style["hi"], style["deep"]),
            color_hi=style["hi"], color_deep=style["deep"],
            level=self._voice_level, message=sanitize_message(msg) if msg else "",
            icon=style["icon"], age=age, duration=duration, phase=phase,
            timestamp=now, trail=trail,
        )

    def _last_paused_message(self) -> str:
        return "Paused"

    # -- integration-friendly aliases ---------------------------------
    def on_event(self, kind, text="", args=None, now=None):
        return self.handle_event(kind, text, args, now)

    def on_state(self, state):
        return self.set_session_state(state)

    def on_thinking(self):
        return self.note_thinking()

    def on_verifier_thinking(self):
        return self.note_thinking()

    def on_action(self, action, args=None):
        """Pre-execution flight hook: accepts Action, dict, or (kind, args)."""
        if args is not None:
            return self.note_action(str(action), args)
        if isinstance(action, dict):
            kind = str(action.get("kind", "action"))
            a = {k: v for k, v in action.items() if k != "kind"}
            return self.note_action(kind, a)
        kind = str(getattr(action, "kind", action))
        a = getattr(action, "args", None)
        text = ""
        describe = getattr(action, "describe", None)
        if callable(describe):
            try:
                text = describe()
            except Exception:
                text = ""
        return self.note_action(kind, a, text)

    def on_listening(self, active, level=None):
        return self.set_listening(active, level)

    def on_pause(self, text=""):
        return self.note_paused(text)

    def on_resume(self):
        with self._lock:
            self._paused = False
            self._paused_message = "Paused"
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._working = False
            self._flight = None
            self._thinking = True
            self._session_state = "running"
            return self._tick_locked(None)

    def on_error(self, msg=""):
        return self.note_error(msg)

    def on_done(self, text=""):
        return self.note_done(text)

    def on_idle(self):
        return self.note_idle()


# ---------------------------------------------------------------------------
# Overlay base + headless renderer
# ---------------------------------------------------------------------------

class CursorOverlay:
    """Common API shared by headless and Tk renderers.

    Integration hooks: ``handle_event(kind, text, args)``,
    ``event_listener(event)`` (accepts session Event/dict),
    ``set_session_state(state)``, ``set_listening(active, level)``,
    ``set_voice_level(level)``, ``note_action(kind, args)`` and the
    ``note_*`` conveniences.
    """
    name = "base"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS):
        self.machine = state_machine or CursorStateMachine()
        self.fps = max(1, min(60, int(fps or DEFAULT_FPS)))
        self._lock = threading.RLock()
        self._started = False
        self._closed = False
        self._hidden = False
        self._updates = 0
        self._last_frame: CursorFrame | None = None
        self.note = ""

    # -- state API -----------------------------------------------------
    def handle_event(self, kind, text="", args=None):
        frame = self.machine.handle_event(kind, text, args)
        self._push(frame)
        return frame

    def event_listener(self, event):
        """Session event_listener-compatible adapter (Event or dict)."""
        if isinstance(event, dict):
            kind = event.get("kind", "")
            text = event.get("text", "")
            args = event.get("args")
            if args is None and "action" in event:
                text = event.get("action") or text
        else:
            kind = getattr(event, "kind", "")
            text = getattr(event, "text", "")
            args = getattr(event, "args", None)
        return self.handle_event(kind, text, args)

    on_session_event = event_listener
    on_event = handle_event

    def set_session_state(self, state):
        return self._push(self.machine.set_session_state(state))

    on_session_state = set_session_state
    on_state = set_session_state

    def set_listening(self, active, level=None):
        return self._push(self.machine.set_listening(active, level))

    on_listening = set_listening

    def on_thinking(self):
        return self._push(self.machine.on_thinking())

    def on_verifier_thinking(self):
        return self._push(self.machine.on_verifier_thinking())

    def on_action(self, action, args=None):
        return self._push(self.machine.on_action(action, args))

    def on_pause(self, text=""):
        return self._push(self.machine.note_paused(text))

    def on_resume(self):
        return self._push(self.machine.on_resume())

    def on_error(self, msg=""):
        return self._push(self.machine.note_error(msg))

    def on_done(self, text=""):
        return self._push(self.machine.note_done(text))

    def on_idle(self):
        return self._push(self.machine.note_idle())

    def set_voice_level(self, level):
        self.machine.set_voice_level(level)
        return self.refresh()

    def note_action(self, kind, args=None, text=""):
        return self._push(self.machine.note_action(kind, args, text))

    def note_thinking(self, text=""):
        return self._push(self.machine.note_thinking(text))

    def note_working(self, target=None, kind="action", text=""):
        return self._push(self.machine.note_working(target, kind, text))

    def note_paused(self, text=""):
        return self._push(self.machine.note_paused(text))

    def note_error(self, message=""):
        return self._push(self.machine.note_error(message))

    def note_done(self, text=""):
        return self._push(self.machine.note_done(text))

    def note_idle(self):
        return self._push(self.machine.note_idle())

    def set_pointer(self, x, y):
        self.machine.set_pointer(x, y)
        return self.refresh()

    def refresh(self, now=None):
        return self._push(self.machine.tick(now))

    tick = refresh

    @property
    def state(self) -> CursorState:
        return self.machine.state

    @property
    def frame(self) -> CursorFrame:
        with self._lock:
            return self._last_frame or self.machine.frame

    @property
    def updates(self) -> int:
        with self._lock:
            return self._updates

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def hidden(self) -> bool:
        with self._lock:
            return self._hidden

    # -- rendering hooks ----------------------------------------------
    def update(self, frame: CursorFrame | None = None):
        if frame is None:
            frame = self.machine.tick()
        with self._lock:
            if self._closed:
                return frame
            self._last_frame = frame
            self._updates += 1
        return frame

    def _push(self, frame: CursorFrame):
        return self.update(frame)

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._started = True
            return True

    def stop(self) -> None:
        with self._lock:
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False

    def hide(self) -> None:
        with self._lock:
            self._hidden = True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._started = False

    def status(self) -> dict:
        return {
            "renderer": self.name,
            "state": self.state.value,
            "started": self.started,
            "closed": self.closed,
            "updates": self.updates,
            "note": self.note,
            "available": self.name != "headless" or "fallback" not in self.note,
        }


class HeadlessCursorOverlay(CursorOverlay):
    """Headless renderer: records frames for tests/logging/in-app use."""
    name = "headless"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS, note: str = "",
                 history: int = 256):
        super().__init__(state_machine=state_machine, fps=fps)
        self.frames: list[CursorFrame] = []
        self.events: list[dict] = []
        self.history_limit = max(1, int(history))
        self.note = note
        self.current_frame: CursorFrame | None = None

    def update(self, frame: CursorFrame | None = None):
        if frame is None:
            frame = self.machine.tick()
        with self._lock:
            if self._closed:
                return frame
            self._last_frame = frame
            self.current_frame = frame
            self._updates += 1
            self.frames.append(frame)
            self.events.append({
                "kind": "cursor_frame", "state": frame.state.value,
                "x": frame.x, "y": frame.y, "message": frame.message,
                "icon": frame.icon, "timestamp": frame.timestamp,
            })
            if len(self.frames) > self.history_limit:
                del self.frames[:-self.history_limit]
            if len(self.events) > max(self.history_limit, 1024):
                del self.events[:-max(self.history_limit, 1024)]
        return frame


# ---------------------------------------------------------------------------
# X11 click-through shaping helper (pure, mockable)
# ---------------------------------------------------------------------------

def _xrectangle_type(ctypes_mod=None):
    import ctypes
    ct = ctypes_mod or ctypes

    class XRectangle(ct.Structure):
        _fields_ = [("x", ct.c_short), ("y", ct.c_short),
                    ("width", ct.c_ushort), ("height", ct.c_ushort)]
    return XRectangle


def apply_click_through(win_id: int, rects=None, *,
                        ctypes_mod=None, x11=None, xext=None, dpy=None,
                        display_name=None, close=True) -> dict:
    """Install an empty X11 ShapeInput region on ``win_id`` (click-through).

    Optionally also sets a bounding region from ``rects``
    (x, y, w, h tuples) so only drawn pixels are visible.  Returns a dict
    with ``ok``/``shape_input``/``shape_bounding``/``error``.  Never raises.

    ``x11``/``xext``/``dpy``/``ctypes_mod`` can be injected for tests.
    """
    result = {"ok": False, "shape_input": False, "shape_bounding": False,
              "error": ""}
    opened = False
    try:
        import ctypes
        ct = ctypes_mod or ctypes

        def _load(names):
            last = None
            for n in names:
                try:
                    return ct.CDLL(n)
                except OSError as exc:
                    last = exc
            raise last or OSError("library unavailable")

        if x11 is None:
            x11 = _load(("libX11.so.6", "libX11.so"))
        if xext is None:
            xext = _load(("libXext.so.6", "libXext.so"))
        x11.XOpenDisplay.restype = ct.c_void_p
        x11.XOpenDisplay.argtypes = [ct.c_char_p]
        x11.XCloseDisplay.argtypes = [ct.c_void_p]
        x11.XFlush.argtypes = [ct.c_void_p]
        if dpy is None:
            name = display_name
            if name is None:
                name = os.environ.get("DISPLAY")
            dpy = x11.XOpenDisplay(name.encode() if isinstance(name, str)
                                   else name)
            if not dpy:
                result["error"] = "XOpenDisplay failed"
                return result
            opened = True
        rect_t = _xrectangle_type(ct)
        xext.XShapeCombineRectangles.argtypes = [
            ct.c_void_p, ct.c_ulong, ct.c_int, ct.c_int, ct.c_int,
            ct.POINTER(rect_t), ct.c_int, ct.c_int, ct.c_int]
        xext.XShapeCombineRectangles.restype = None

        def _combine(kind, boxes, x_off=0, y_off=0):
            arr = None
            n = 0
            if boxes:
                arr = (rect_t * len(boxes))(
                    *[rect_t(int(round(x) + x_off), int(round(y) + y_off),
                             max(0, int(round(w))), max(0, int(round(h))))
                      for (x, y, w, h) in boxes])
                n = len(boxes)
            # kind: 0 ShapeBounding, 2 ShapeInput; op 0 ShapeSet.
            xext.XShapeCombineRectangles(dpy, int(win_id), kind, 0, 0,
                                         arr, n, 0, 0)

        if rects is not None:
            _combine(0, rects)
            result["shape_bounding"] = True
        # Empty input region: all pointer/keyboard events pass through.
        _combine(2, None)
        result["shape_input"] = True
        x11.XFlush(dpy)
        if close and opened:
            x11.XCloseDisplay(dpy)
            opened = False
        result["ok"] = True
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        try:
            if opened and dpy is not None and x11 is not None:
                x11.XCloseDisplay(dpy)
        except Exception:
            pass
        return result


def x11_toplevel_id(win_id: int, *, ctypes_mod=None, x11=None,
                    display_name=None) -> int | None:
    """Find the top-level ancestor X window id via XQueryTree (best effort)."""
    dpy = None
    try:
        import ctypes
        ct = ctypes_mod or ctypes
        if x11 is None:
            for name in ("libX11.so.6", "libX11.so"):
                try:
                    x11 = ct.CDLL(name)
                    break
                except OSError:
                    continue
        if x11 is None:
            return None
        x11.XOpenDisplay.restype = ct.c_void_p
        x11.XOpenDisplay.argtypes = [ct.c_char_p]
        x11.XCloseDisplay.argtypes = [ct.c_void_p]
        x11.XDefaultScreen.restype = ct.c_int
        x11.XDefaultScreen.argtypes = [ct.c_void_p]
        x11.XRootWindow.restype = ct.c_ulong
        x11.XRootWindow.argtypes = [ct.c_void_p, ct.c_int]
        x11.XQueryTree.argtypes = [
            ct.c_void_p, ct.c_ulong, ct.POINTER(ct.c_ulong),
            ct.POINTER(ct.c_ulong), ct.POINTER(ct.POINTER(ct.c_ulong)),
            ct.POINTER(ct.c_uint)]
        name = display_name if display_name is not None \
            else os.environ.get("DISPLAY")
        dpy = x11.XOpenDisplay(name.encode() if isinstance(name, str) else name)
        if not dpy:
            return None
        root = x11.XRootWindow(dpy, x11.XDefaultScreen(dpy))
        win = int(win_id)
        for _ in range(16):
            root_ret, parent_ret = ct.c_ulong(), ct.c_ulong()
            kids = ct.POINTER(ct.c_ulong)()
            n = ct.c_uint(0)
            if not x11.XQueryTree(dpy, win, ct.byref(root_ret),
                                  ct.byref(parent_ret), ct.byref(kids),
                                  ct.byref(n)):
                return None
            if parent_ret.value in (0, root):
                return win
            win = int(parent_ret.value)
        return None
    except Exception:
        return None
    finally:
        try:
            if dpy is not None and x11 is not None:
                x11.XCloseDisplay(dpy)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Tk renderer (X11 system-wide overlay, daemon thread)
# ---------------------------------------------------------------------------

class _X11Shaper:
    """Small persistent-Display XShape updater (Tk shape sync)."""

    def __init__(self, display_name=None, ctypes_mod=None, x11=None,
                 xext=None, dpy=None):
        import ctypes
        ct = ctypes_mod or ctypes
        self._ct = ct

        def _load(names):
            last = None
            for n in names:
                try:
                    return ct.CDLL(n)
                except OSError as exc:
                    last = exc
            raise last or OSError("library unavailable")

        self._x11 = x11 or _load(("libX11.so.6", "libX11.so"))
        self._xext = xext or _load(("libXext.so.6", "libXext.so"))
        vp, ul, ci = ct.c_void_p, ct.c_ulong, ct.c_int
        self._vp, self._ul, self._ci = vp, ul, ci
        self._x11.XOpenDisplay.restype = vp
        self._x11.XOpenDisplay.argtypes = [ct.c_char_p]
        self._x11.XCloseDisplay.argtypes = [vp]
        self._x11.XFlush.argtypes = [vp]
        self._rect_t = _xrectangle_type(ct)
        self._xext.XShapeCombineRectangles.argtypes = [
            vp, ul, ci, ci, ci, ct.POINTER(self._rect_t), ci, ci, ci]
        self._xext.XShapeCombineRectangles.restype = None
        self._opened = False
        if dpy is None:
            name = display_name
            if name is None:
                name = os.environ.get("DISPLAY")
            dpy = self._x11.XOpenDisplay(
                name.encode() if isinstance(name, str) else name)
            if not dpy:
                raise RuntimeError("XOpenDisplay failed")
            self._opened = True
        self._dpy = dpy

    def apply(self, win_id: int, rects, *, input_empty: bool = True) -> None:
        ct = self._ct
        arr = None
        n = 0
        if rects:
            arr = (self._rect_t * len(rects))(*[
                self._rect_t(int(round(x)), int(round(y)),
                             max(0, int(round(w))), max(0, int(round(h))))
                for (x, y, w, h) in rects])
            n = len(rects)
        # 0 = ShapeBounding, 2 = ShapeInput, op 0 = ShapeSet.
        self._xext.XShapeCombineRectangles(
            self._dpy, int(win_id), 0, 0, 0, arr, n, 0, 0)
        if input_empty:
            self._xext.XShapeCombineRectangles(
                self._dpy, int(win_id), 2, 0, 0, None, 0, 0, 0)
        self._x11.XFlush(self._dpy)

    def close(self) -> None:
        try:
            if self._opened and self._dpy:
                self._x11.XCloseDisplay(self._dpy)
        finally:
            self._opened = False
            self._dpy = None


class TkCursorOverlay(CursorOverlay):
    """X11 overlay drawn by Tk in a daemon thread.

    Uses the shared Pillow RGBA renderer so the Tk and ctypes X11 renderers
    show the same Freefall-style droplet, effects and capsule with
    transparent corners.  The window's XShape bounding region is derived
    from the bitmap's alpha mask and ShapeInput stays empty (click-through),
    so no opaque window box/backdrop is ever visible.

    Own cursor is independent of the real pointer by default
    (``track_pointer=False``); the pointer is queried once at startup only
    when the machine does not know its own position.  ``track_pointer=True``
    (or ``OPENSKYDIVE_CURSOR_TRACK_POINTER=1``) restores legacy follow mode.
    Tk lives entirely in one worker thread; producer threads call the
    thread-safe state/update methods.  Click-through is installed before
    mapping; if it fails the overlay refuses to show and ``start()`` raises
    BackendUnavailable.
    """
    name = "tk"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS, *,
                 hotspot: tuple[float, float] = _HOTSPOT,
                 require_click_through: bool = True,
                 track_pointer: bool = False):
        super().__init__(state_machine=state_machine, fps=fps)
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable(
                "Tk cursor overlay requires DISPLAY (X11).")
        if not _PIL_AVAILABLE:
            raise BackendUnavailable(
                "Pillow (PIL) is required for Tk cursor overlay.")
        try:
            import tkinter as tk  # noqa: F401
        except Exception as exc:
            raise BackendUnavailable(f"tkinter unavailable: {exc}") from exc
        self._tk = None
        self.hotspot = (float(hotspot[0]), float(hotspot[1]))
        self.track_pointer = bool(track_pointer) or _env_track_pointer()
        self.require_click_through = bool(require_click_through)
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._ready = threading.Event()
        self._error: str | None = None
        self._latest_frame: CursorFrame | None = None
        self._wake_pending = False
        self._visible = True
        self._shape_ok = False
        self._photo = None
        self._renderer = "tk"
        self.note = ""

    # -- producer-side API --------------------------------------------
    def update(self, frame: CursorFrame | None = None):
        with self._lock:
            if self._closed:
                return frame if frame is not None else self.machine.tick()
            if frame is None:
                frame = self.machine.tick()
            self._last_frame = frame
            self._updates += 1
            self._latest_frame = frame
        self._wake.set()
        return frame

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                self._started = True
                return True
            self._started = True
            self._stop_evt.clear()
            self._ready.clear()
            self._error = None
            self._thread = threading.Thread(
                target=self._run, name="cursor-overlay-tk", daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout=3.0):
            self._error = self._error or "Tk cursor overlay start timed out"
            self._stop_thread()
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        if self._error:
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        self.note = "X11 Tk cursor overlay (RGBA bitmap, XShape click-through)"
        return True

    def _stop_thread(self):
        self._stop_evt.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive() \
                and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._thread = None

    def stop(self) -> None:
        self._stop_thread()
        with self._lock:
            self._started = False

    def close(self) -> None:
        self._stop_thread()
        with self._lock:
            self._closed = True
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False
            self._visible = True
        self._wake.set()

    def hide(self) -> None:
        with self._lock:
            self._hidden = True
            self._visible = False
        self._wake.set()

    def status(self) -> dict:
        d = super().status()
        d["shape_ok"] = self._shape_ok
        d["error"] = self._error or ""
        d["track_pointer"] = self.track_pointer
        return d

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _make_photo(tk, img):
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = base64.b64encode(buf.getvalue()).decode("ascii")
        return tk.PhotoImage(data=data, format="png")

    @staticmethod
    def _shape_window_ids(root) -> list[int]:
        wins: list[int] = []
        try:
            wid = int(root.winfo_id())
            wins.append(wid)
            top = x11_toplevel_id(wid)
            if top and top not in wins:
                wins.append(top)
        except Exception:
            pass
        return wins

    def _install_click_through(self, root, rects=None) -> dict:
        wins = self._shape_window_ids(root)
        if not wins:
            return {"ok": False, "error": "no winfo_id"}
        if rects is None:
            frame = CursorFrame()
            layout = layout_cursor_frame(
                frame, hotspot_y=self.hotspot[1])
            img = render_cursor_image(
                frame, layout, 0.0, 0.0,
                layout["tip_x"], layout["tip_y"])
            rects = image_mask_rects(img)
        last = {"ok": False, "error": "no windows shaped"}
        for w in wins:
            last = apply_click_through(w, rects)
            if not last.get("ok"):
                return last
        return last

    @staticmethod
    def _bounding_shape_rects(width: int, height: int,
                              has_message: bool = False) -> list[tuple]:
        """Legacy helper: tight alpha-derived mask (never a dark disc)."""
        frame = CursorFrame(message="Done" if has_message else "")
        layout = layout_cursor_frame(frame)
        img = render_cursor_image(
            frame, layout, 0.0, 0.0, layout["tip_x"], layout["tip_y"])
        return image_mask_rects(img)

    # -- worker thread ------------------------------------------------
    def _run(self):
        root = canvas = None
        tk = None
        shaper = None
        item = None
        photo = None
        try:
            import tkinter as tk_mod
            tk = tk_mod
            if not _PIL_AVAILABLE:
                raise RuntimeError("Pillow (PIL) required for cursor renderer")
            root = tk.Tk()
            root.withdraw()
            try:
                root.title("")  # no WM_NAME app title for window listers
            except Exception:
                pass
            try:
                root.overrideredirect(True)
            except Exception:
                pass
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            try:
                root.configure(bg="#000000")
            except Exception:
                pass
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
            measure = _default_measure
            pointer_queried = False
            if should_poll_pointer(self.track_pointer, pointer_queried,
                                   self.machine.pointer_known):
                try:
                    px, py = root.winfo_pointerxy()
                    if px is not None and py is not None \
                            and int(px) >= 0 and int(py) >= 0:
                        self.machine.set_pointer(px, py)
                except Exception:
                    pass
                pointer_queried = True
            frame = self.machine.tick()
            layout = layout_cursor_frame(
                frame, measure, hotspot_y=self.hotspot[1])
            width, height = int(layout["width"]), int(layout["height"])
            fx = max(0.0, min(float(screen_w - 1), float(frame.x)))
            fy = max(0.0, min(float(screen_h - 1), float(frame.y)))
            ox = max(0, min(max(0, screen_w - width),
                            int(round(fx - layout["tip_x"]))))
            oy = max(0, min(max(0, screen_h - height),
                            int(round(fy - layout["tip_y"]))))
            canvas = tk.Canvas(root, width=width, height=height, bg="#000000",
                               highlightthickness=0, bd=0)
            canvas.pack()
            root.geometry(f"{width}x{height}+{ox}+{oy}")
            root.update_idletasks()
            img = render_cursor_image(frame, layout, ox, oy, fx, fy)
            rects = image_mask_rects(img)
            shape_result = self._install_click_through(root, rects)
            self._shape_ok = bool(shape_result.get("ok"))
            if self.require_click_through and not self._shape_ok:
                err = shape_result.get("error") or "unknown shape failure"
                raise RuntimeError(f"click-through unavailable: {err}")
            shaper = _X11Shaper()
            photo = self._make_photo(tk, img)
            self._photo = photo
            item = canvas.create_image(0, 0, anchor="nw", image=photo)
            root.deiconify()
            root.update_idletasks()
            win_ids = self._shape_window_ids(root)
            for wid in win_ids:
                try:
                    shaper.apply(wid, rects, input_empty=True)
                except Exception:
                    pass
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            try:
                if shaper is not None:
                    shaper.close()
            except Exception:
                pass
            try:
                if root is not None:
                    root.destroy()
            except Exception:
                pass
            self._ready.set()
            with self._lock:
                self._started = False
            return

        self._tk = tk
        self._ready.set()
        interval = 1.0 / self.fps
        shown = True
        last_geom = (ox, oy, width, height)
        last_size = (width, height)
        last_rects = rects
        try:
            while not self._stop_evt.is_set():
                t0 = time.monotonic()
                if should_poll_pointer(self.track_pointer, pointer_queried,
                                       self.machine.pointer_known):
                    try:
                        px, py = root.winfo_pointerxy()
                        if px is not None and py is not None \
                                and int(px) >= 0 and int(py) >= 0:
                            self.machine.set_pointer(px, py)
                    except Exception:
                        pass
                    pointer_queried = True
                frame = self.machine.tick(t0)
                with self._lock:
                    self._last_frame = frame
                    self._latest_frame = frame
                    hidden = self._hidden
                # While OpenSkydive is driving (thinking/working) hide the
                # OS pointer so the visible moving cursor is the OpenSkydive
                # overlay cursor; restore the user's pointer position and
                # visibility again when idle/done/paused.
                want_hide = frame.state in (
                    CursorState.THINKING, CursorState.WORKING)
                if xfixes is not None and want_hide != cursor_hidden:
                    try:
                        if want_hide:
                            saved_pointer = _real_pointer_xy()
                            xfixes.XFixesHideCursor(dpy, root)
                            cursor_hidden = True
                        else:
                            if saved_pointer is not None:
                                cur = _real_pointer_xy()
                                own = self.machine.pointer
                                if (cur is not None and own is not None
                                        and math.hypot(
                                            cur[0] - float(own[0]),
                                            cur[1] - float(own[1])) <= 4.0):
                                    x11.XWarpPointer(
                                        dpy, 0, root, 0, 0, 0, 0,
                                        int(round(float(saved_pointer[0]))),
                                        int(round(float(saved_pointer[1]))))
                            xfixes.XFixesShowCursor(dpy, root)
                            cursor_hidden = False
                            saved_pointer = None
                        x11.XFlush(dpy)
                    except Exception:
                        pass
                try:
                    if hidden and shown:
                        root.withdraw()
                        shown = False
                    elif not hidden and not shown:
                        root.deiconify()
                        shown = True
                    if not hidden:
                        layout = layout_cursor_frame(
                            frame, measure, hotspot_y=self.hotspot[1])
                        width = int(layout["width"])
                        height = int(layout["height"])
                        fx = max(0.0, min(float(screen_w - 1),
                                          float(frame.x)))
                        fy = max(0.0, min(float(screen_h - 1),
                                          float(frame.y)))
                        ox = max(0, min(max(0, screen_w - width),
                                        int(round(fx - layout["tip_x"]))))
                        oy = max(0, min(max(0, screen_h - height),
                                        int(round(fy - layout["tip_y"]))))
                        geom = (ox, oy, width, height)
                        size = (width, height)
                        if size != last_size:
                            canvas.configure(width=width, height=height)
                            last_size = size
                        if geom != last_geom:
                            root.geometry(
                                f"{width}x{height}+{ox}+{oy}")
                        img = render_cursor_image(frame, layout, ox, oy,
                                                  fx, fy)
                        rects = image_mask_rects(img)
                        photo = self._make_photo(tk, img)
                        self._photo = photo
                        canvas.itemconfigure(item, image=photo)
                        root.update()
                        if rects != last_rects or geom != last_geom:
                            for wid in win_ids:
                                try:
                                    shaper.apply(wid, rects,
                                                 input_empty=True)
                                except Exception:
                                    pass
                            last_rects = rects
                        last_geom = geom
                except Exception:
                    pass  # never let a paint error kill the overlay loop
                self._wake.clear()
                remaining = interval - (time.monotonic() - t0)
                if remaining > 0:
                    self._wake.wait(remaining)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
        finally:
            try:
                if item is not None and canvas is not None:
                    canvas.delete(item)
                self._photo = None
                photo = None
            except Exception:
                pass
            try:
                if shaper is not None:
                    shaper.close()
            except Exception:
                pass
            try:
                if root is not None:
                    root.destroy()
            except Exception:
                pass
            self._tk = None
            with self._lock:
                self._started = False
            self._ready.set()


# ---------------------------------------------------------------------------
# Pure-ctypes X11 renderer pushing Pillow RGBA bitmaps to X11
# ---------------------------------------------------------------------------

def _wait_for_machine_flight(machine: CursorStateMachine, *,
                             stop_event=None, timeout: float = 2.5) -> float:
    """Sleep until the state machine's current flight lands (bounded)."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    t_start = time.monotonic()
    while time.monotonic() < deadline:
        if stop_event is not None:
            try:
                if stop_event.is_set():
                    return time.monotonic() - t_start
            except Exception:
                pass
        with machine._lock:
            plan = machine._flight
            if plan is None:
                return time.monotonic() - t_start
            end = machine._flight_started + float(plan.get("duration", 0.0))
        rem = end - time.monotonic()
        if rem <= 0.0:
            return time.monotonic() - t_start
        time.sleep(min(0.02, rem))
    return time.monotonic() - t_start


class SystemCursorOverlay(CursorOverlay):
    """System-wide X11 cursor overlay (Pillow RGBA -> X11 bitmap).

    Preferred mode: when a compositor owns ``_NET_WM_CM_Sn`` and a 32-bit
    TrueColor visual exists, an override-redirect 32-bit ARGB window is used
    with per-pixel alpha (smooth anti-aliased edges, transparent background)
    and empty ShapeInput for click-through.

    Fallback: on non-composited displays the same RGBA frame is thresholded
    (alpha > ~40-64) into a tight 1-bit XShape bounding region and pushed as
    a depth-24 bitmap; unpainted pixels are clipped away entirely (never an
    opaque dark disc/square backdrop).  ShapeInput remains empty so clicks
    always pass through.

    Own cursor is independent of the real pointer by default
    (``track_pointer=False``): the X pointer is queried once at startup only
    when the machine does not know its own position, and the machine's own
    position then moves only by action flights.  ``track_pointer=True`` (or
    ``OPENSKYDIVE_CURSOR_TRACK_POINTER=1``) restores legacy follow mode.
    No focus, no grabs, never warps or hides the real pointer.
    """
    name = "x11"

    # Xlib constants
    _CW_BACK_PIXEL = 1 << 1
    _CW_BORDER_PIXEL = 1 << 3
    _CW_OVERRIDE_REDIRECT = 1 << 9
    _CW_COLORMAP = 1 << 13
    _SHAPE_BOUNDING = 0
    _SHAPE_INPUT = 2
    _SHAPE_SET = 0

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS,
                 hotspot: tuple[float, float] = _HOTSPOT,
                 require_click_through: bool = True,
                 track_pointer: bool = False):
        super().__init__(state_machine=state_machine, fps=fps)
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable(
                "System cursor overlay requires DISPLAY (X11).")
        if not _PIL_AVAILABLE:
            raise BackendUnavailable(
                "Pillow (PIL) is required for cursor rendering.")
        self.hotspot = (float(hotspot[0]), float(hotspot[1]))
        self.track_pointer = bool(track_pointer) or _env_track_pointer()
        self.require_click_through = bool(require_click_through)
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._ready = threading.Event()
        self._error: str | None = None
        self._latest_frame: CursorFrame | None = None
        self._shape_ok = False
        self._visible = True
        self._render_mode = ""
        self.note = ""

    def update(self, frame: CursorFrame | None = None):
        with self._lock:
            if self._closed:
                return frame if frame is not None else self.machine.tick()
            if frame is None:
                frame = self.machine.tick()
            self._last_frame = frame
            self._updates += 1
            self._latest_frame = frame
        self._wake.set()
        return frame

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                self._started = True
                return True
            self._started = True
            self._stop_evt.clear()
            self._ready.clear()
            self._error = None
            self._thread = threading.Thread(
                target=self._run, name="cursor-overlay-x11", daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout=3.0):
            self._error = self._error or "X11 cursor overlay start timed out"
            self._stop_thread()
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        if self._error:
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        mode = self._render_mode or "mask"
        self.note = (f"X11 system cursor overlay ({mode}, "
                     "click-through via XShape)")
        return True

    def _stop_thread(self):
        self._stop_evt.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive() \
                and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._thread = None

    def stop(self) -> None:
        self._stop_thread()
        with self._lock:
            self._started = False

    def close(self) -> None:
        self._stop_thread()
        with self._lock:
            self._closed = True
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False
            self._visible = True
        self._wake.set()

    def hide(self) -> None:
        with self._lock:
            self._hidden = True
            self._visible = False
        self._wake.set()

    def status(self) -> dict:
        d = super().status()
        d["shape_ok"] = self._shape_ok
        d["error"] = self._error or ""
        d["render_mode"] = self._render_mode
        d["track_pointer"] = self.track_pointer
        return d

    def wait_for_flight(self, *, stop_event=None, timeout: float = 2.5) -> float:
        """Block until the own cursor's flight reaches its target."""
        return _wait_for_machine_flight(
            self.machine, stop_event=stop_event, timeout=timeout)

    # -- worker thread ------------------------------------------------
    def _run(self):
        import ctypes
        ct = ctypes
        x11 = xext = dpy = win = gc = None
        xfixes = None
        cursor_hidden = False
        saved_pointer = None
        root = 0
        cmap = 0
        image_cache: dict[tuple, list] = {}
        try:
            def _load(names):
                last = None
                for n in names:
                    try:
                        return ct.CDLL(n)
                    except OSError as exc:
                        last = exc
                raise last or OSError("library unavailable")

            if not _PIL_AVAILABLE:
                raise RuntimeError("Pillow (PIL) required for cursor renderer")
            x11 = _load(("libX11.so.6", "libX11.so"))
            xext = _load(("libXext.so.6", "libXext.so"))
            xfixes = None
            try:
                xfixes = _load(("libXfixes.so.3", "libXfixes.so", "libXfixes.so.4"))
                xfixes.XFixesHideCursor.argtypes = [ct.c_void_p, ct.c_ulong]
                xfixes.XFixesHideCursor.restype = None
                xfixes.XFixesShowCursor.argtypes = [ct.c_void_p, ct.c_ulong]
                xfixes.XFixesShowCursor.restype = None
            except Exception:
                xfixes = None
            vp, ul, ci = ct.c_void_p, ct.c_ulong, ct.c_int

            class XSetWindowAttributes(ct.Structure):
                _fields_ = [
                    ("background_pixmap", ul),
                    ("background_pixel", ul),
                    ("border_pixmap", ul),
                    ("border_pixel", ul),
                    ("bit_gravity", ci),
                    ("win_gravity", ci),
                    ("backing_store", ci),
                    ("backing_planes", ul),
                    ("backing_pixel", ul),
                    ("save_under", ci),
                    ("event_mask", ct.c_long),
                    ("do_not_propagate_mask", ct.c_long),
                    ("override_redirect", ci),
                    ("colormap", ul),
                    ("cursor", ul),
                ]

            class XVisualInfo(ct.Structure):
                _fields_ = [
                    ("visual", vp),
                    ("visualid", ul),
                    ("screen", ci),
                    ("depth", ci),
                    ("c_class", ci),
                    ("red_mask", ul),
                    ("green_mask", ul),
                    ("blue_mask", ul),
                    ("colormap_size", ci),
                    ("bits_per_rgb", ci),
                ]

            class XImageHdr(ct.Structure):
                _fields_ = [
                    ("width", ci), ("height", ci), ("xoffset", ci),
                    ("format", ci), ("data", vp),
                    ("byte_order", ci), ("bitmap_unit", ci),
                    ("bitmap_bit_order", ci), ("bitmap_pad", ci),
                    ("depth", ci), ("bytes_per_line", ci),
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
            x11.XCreateSimpleWindow.restype = ul
            x11.XCreateSimpleWindow.argtypes = [
                vp, ul, ci, ci, ct.c_uint, ct.c_uint, ct.c_uint, ul, ul]
            x11.XCreateWindow.restype = ul
            x11.XCreateWindow.argtypes = [
                vp, ul, ci, ci, ct.c_uint, ct.c_uint, ct.c_uint, ci,
                ct.c_uint, vp, ul, vp]
            x11.XCreateColormap.restype = ul
            x11.XCreateColormap.argtypes = [vp, ul, vp, ci]
            x11.XFreeColormap.argtypes = [vp, ul]
            x11.XChangeWindowAttributes.argtypes = [
                vp, ul, ul, ct.POINTER(XSetWindowAttributes)]
            x11.XStoreName.argtypes = [vp, ul, ct.c_char_p]
            x11.XSelectInput.argtypes = [vp, ul, ct.c_long]
            x11.XMapRaised.argtypes = [vp, ul]
            x11.XUnmapWindow.argtypes = [vp, ul]
            x11.XRaiseWindow.argtypes = [vp, ul]
            x11.XMoveResizeWindow.argtypes = [
                vp, ul, ci, ci, ct.c_uint, ct.c_uint]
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
            x11.XQueryPointer.restype = ci
            x11.XQueryPointer.argtypes = [
                vp, ul, ct.POINTER(ul), ct.POINTER(ul),
                ct.POINTER(ci), ct.POINTER(ci),
                ct.POINTER(ci), ct.POINTER(ci), ct.POINTER(ct.c_uint)]
            x11.XWarpPointer.restype = ci
            x11.XWarpPointer.argtypes = [
                vp, ul, ul, ci, ci, ct.c_uint, ct.c_uint, ci, ci]
            x11.XInternAtom.restype = ul
            x11.XInternAtom.argtypes = [vp, ct.c_char_p, ci]
            x11.XGetSelectionOwner.restype = ul
            x11.XGetSelectionOwner.argtypes = [vp, ul]
            x11.XMatchVisualInfo.restype = ci
            x11.XMatchVisualInfo.argtypes = [vp, ci, ci, ci, vp]
            x11.XChangeProperty.argtypes = [
                vp, ul, ul, ul, ci, ci, vp, ci]
            x11.XCreateImage.restype = vp
            x11.XCreateImage.argtypes = [
                vp, vp, ct.c_uint, ci, ci, vp, ct.c_uint, ct.c_uint, ci, ci]
            x11.XPutImage.argtypes = [
                vp, ul, vp, vp, ci, ci, ci, ci, ct.c_uint, ct.c_uint]
            x11.XDestroyImage.argtypes = [vp]

            rect_t = _xrectangle_type(ct)
            xext.XShapeQueryExtension.restype = ci
            xext.XShapeQueryExtension.argtypes = [
                vp, ct.POINTER(ci), ct.POINTER(ci),
                ct.POINTER(ci), ct.POINTER(ci)]
            xext.XShapeCombineRectangles.argtypes = [
                vp, ul, ci, ci, ci, ct.POINTER(rect_t), ci, ci, ci]
            xext.XShapeCombineRectangles.restype = None

            dpy = x11.XOpenDisplay(None)
            if not dpy:
                raise RuntimeError("XOpenDisplay failed")
            screen = x11.XDefaultScreen(dpy)
            root = x11.XRootWindow(dpy, screen)
            sw = max(1, int(x11.XDisplayWidth(dpy, screen)))
            sh = max(1, int(x11.XDisplayHeight(dpy, screen)))

            # Probe XShape extension (required for click-through).
            a, b, c, d = ci(), ci(), ci(), ci()
            if not xext.XShapeQueryExtension(
                    dpy, ct.byref(a), ct.byref(b), ct.byref(c), ct.byref(d)):
                raise RuntimeError("XShape extension unavailable")

            # Choose ARGB (composited) vs 1-bit XShape mask fallback.
            has_comp = False
            try:
                cm_atom = x11.XInternAtom(
                    dpy, f"_NET_WM_CM_S{screen}".encode(), 0)
                owner = x11.XGetSelectionOwner(dpy, cm_atom) if cm_atom else 0
                has_comp = bool(owner)
            except Exception:
                has_comp = False
            vi = XVisualInfo()
            has_argb_visual = False
            try:
                has_argb_visual = bool(x11.XMatchVisualInfo(
                    dpy, screen, 32, 4, ct.byref(vi)))  # TrueColor = 4
            except Exception:
                has_argb_visual = False
            use_argb = bool(has_comp and has_argb_visual)
            force_argb = os.environ.get(
                "OPENSKYDIVE_CURSOR_ARGB", "").strip().lower()
            if force_argb in ("0", "false", "off", "no"):
                use_argb = False
            elif force_argb in ("1", "true", "on", "yes") and has_argb_visual:
                use_argb = True
            default_depth = int(x11.XDefaultDepth(dpy, screen))
            default_visual = x11.XDefaultVisual(dpy, screen)
            if not use_argb and default_depth not in (24, 32):
                raise RuntimeError(
                    f"unsupported X11 default depth {default_depth}")

            attr = XSetWindowAttributes()
            if use_argb:
                cmap = int(x11.XCreateColormap(
                    dpy, root, ct.c_void_p(vi.visual), 0))
                attr.background_pixel = 0
                attr.border_pixel = 0
                attr.override_redirect = 1
                attr.colormap = cmap
                mask = (self._CW_BACK_PIXEL | self._CW_BORDER_PIXEL
                        | self._CW_OVERRIDE_REDIRECT | self._CW_COLORMAP)
                win = x11.XCreateWindow(
                    dpy, root, 0, 0, _BASE_WIN_W, _BASE_WIN_H, 0, 32, 1,
                    ct.c_void_p(vi.visual), mask, ct.byref(attr))
            else:
                win = x11.XCreateSimpleWindow(
                    dpy, root, 0, 0, _BASE_WIN_W, _BASE_WIN_H, 0, 0, 0)
                if win:
                    attr.background_pixel = 0
                    attr.override_redirect = 1
                    x11.XChangeWindowAttributes(
                        dpy, win,
                        self._CW_BACK_PIXEL | self._CW_OVERRIDE_REDIRECT,
                        ct.byref(attr))
            if not win:
                raise RuntimeError("X window creation failed")

            # Overlay hygiene: no WM_NAME app title, skip taskbar/pager,
            # non-focusable override-redirect notification window.
            try:
                def atom(name: str) -> int:
                    return int(x11.XInternAtom(dpy, name.encode(), 0))

                def change_prop(name: str, prop_type: int, values) -> None:
                    arr = (ul * len(values))(*[int(v) for v in values])
                    x11.XChangeProperty(
                        dpy, win, atom(name), int(prop_type), 32, 0,
                        ct.cast(arr, vp), len(values))

                net_state = [atom("_NET_WM_STATE_SKIP_TASKBAR"),
                             atom("_NET_WM_STATE_SKIP_PAGER"),
                             atom("_NET_WM_STATE_ABOVE"),
                             atom("_NET_WM_STATE_STICKY")]
                change_prop("_NET_WM_STATE", 4, net_state)  # XA_ATOM
                change_prop("_NET_WM_WINDOW_TYPE", 4,
                            [atom("_NET_WM_WINDOW_TYPE_NOTIFICATION")])
                # WM_HINTS: flags=InputHint(1), input=False -> no focus.
                change_prop("WM_HINTS", atom("WM_HINTS"),
                            [1, 0, 0, 0, 0, 0, 0, 0, 0])
                x11.XStoreName(dpy, win, b"")
            except Exception:
                pass
            x11.XSelectInput(dpy, win, 0)  # never receive input events
            gc = x11.XCreateGC(dpy, win, 0, None)
            if not gc:
                raise RuntimeError("XCreateGC failed")

            # XImage cache (reuse per geometry / mode).
            def _destroy_images():
                for ent in list(image_cache.values()):
                    try:
                        hdr = ct.cast(ent[0], ct.POINTER(XImageHdr))
                        hdr.contents.data = None
                        x11.XDestroyImage(ent[0])
                    except Exception:
                        pass
                image_cache.clear()

            def _get_image(key: str, w: int, h: int):
                k = (key, int(w), int(h))
                ent = image_cache.get(k)
                if ent is not None:
                    return ent
                if len(image_cache) > 6:
                    _destroy_images()
                nbytes = int(w) * int(h) * 4
                buf = (ct.c_char * nbytes)()
                depth = 32 if key == "argb" else int(default_depth)
                visual = (ct.c_void_p(vi.visual) if key == "argb"
                          else ct.c_void_p(default_visual))
                ptr = x11.XCreateImage(
                    dpy, visual, depth, 2, 0, ct.cast(buf, vp),
                    int(w), int(h), 32, int(w) * 4)
                if not ptr:
                    raise RuntimeError("XCreateImage failed")
                try:
                    hdr = ct.cast(ptr, ct.POINTER(XImageHdr)).contents
                    if int(hdr.bits_per_pixel) != 32:
                        raise RuntimeError(
                            f"unsupported bits_per_pixel {hdr.bits_per_pixel}")
                except Exception:
                    try:
                        hdr = ct.cast(ptr, ct.POINTER(XImageHdr))
                        hdr.contents.data = None
                        x11.XDestroyImage(ptr)
                    except Exception:
                        pass
                    raise
                ent = [ptr, buf, nbytes]
                image_cache[k] = ent
                return ent

            def _put_bitmap(key: str, data: bytes, w: int, h: int) -> None:
                ent = _get_image(key, w, h)
                if len(data) != ent[2]:
                    raise ValueError("pixel buffer size mismatch")
                ct.memmove(ct.addressof(ent[1]), data, len(data))
                x11.XPutImage(dpy, win, gc, ent[0], 0, 0, 0, 0,
                              int(w), int(h))

            def _combine_shape(kind: int, rects) -> None:
                arr = None
                n = 0
                if rects:
                    arr = (rect_t * len(rects))(*[
                        rect_t(int(round(x)), int(round(y)),
                               max(0, int(round(w))),
                               max(0, int(round(h))))
                        for (x, y, w, h) in rects])
                    n = len(rects)
                xext.XShapeCombineRectangles(
                    dpy, win, kind, 0, 0, arr, n, 0, 0)

            # Install click-through (+ tight bounding shape in mask mode)
            # BEFORE mapping the window.
            measure = _default_measure
            pointer_queried = False

            def _query_pointer():
                nonlocal pointer_queried
                if not should_poll_pointer(
                        self.track_pointer, pointer_queried,
                        self.machine.pointer_known):
                    return
                try:
                    rr, rc, rx, ry, wx, wy = (
                        ul(), ul(), ci(), ci(), ci(), ci())
                    maskq = ct.c_uint()
                    if x11.XQueryPointer(
                            dpy, root, ct.byref(rr), ct.byref(rc),
                            ct.byref(rx), ct.byref(ry), ct.byref(wx),
                            ct.byref(wy), ct.byref(maskq)):
                        self.machine.set_pointer(rx.value, ry.value)
                except Exception:
                    pass
                pointer_queried = True

            def _real_pointer_xy():
                """Current root-window pointer coords (screen pixels)."""
                try:
                    rr, rc, rx, ry, wx, wy = (
                        ul(), ul(), ci(), ci(), ci(), ci())
                    maskq = ct.c_uint()
                    if x11.XQueryPointer(
                            dpy, root, ct.byref(rr), ct.byref(rc),
                            ct.byref(rx), ct.byref(ry), ct.byref(wx),
                            ct.byref(wy), ct.byref(maskq)):
                        return (int(rx.value), int(ry.value))
                except Exception:
                    pass
                return None

            def _geometry(frame: CursorFrame, layout: dict):
                width, height = int(layout["width"]), int(layout["height"])
                fx = max(0.0, min(float(sw - 1), float(frame.x)))
                fy = max(0.0, min(float(sh - 1), float(frame.y)))
                ox = int(round(fx - layout["tip_x"]))
                oy = int(round(fy - layout["tip_y"]))
                ox = max(0, min(max(0, sw - width), ox))
                oy = max(0, min(max(0, sh - height), oy))
                return width, height, fx, fy, ox, oy

            _query_pointer()
            frame = self.machine.tick()
            layout = layout_cursor_frame(
                frame, measure, hotspot_y=self.hotspot[1])
            width, height, fx, fy, ox, oy = _geometry(frame, layout)
            img = render_cursor_image(frame, layout, ox, oy, fx, fy)
            rects = image_mask_rects(img)
            shape_res = apply_click_through(
                win, rects if not use_argb else None,
                ctypes_mod=ct, x11=x11, xext=xext, dpy=dpy, close=False)
            self._shape_ok = bool(shape_res.get("ok"))
            if not self._shape_ok:
                err = shape_res.get("error") or "unknown shape failure"
                raise RuntimeError(f"click-through unavailable: {err}")
            # apply_click_through installed argtypes for its own XRectangle
            # class; re-bind for our direct bounding-shape updates.
            xext.XShapeCombineRectangles.argtypes = [
                vp, ul, ci, ci, ci, ct.POINTER(rect_t), ci, ci, ci]
            x11.XMoveResizeWindow(dpy, win, ox, oy, width, height)
            if use_argb:
                data = image_to_argb_bytes(img)
                _put_bitmap("argb", data, width, height)
            else:
                data = image_to_rgb24_bytes(img)
                _put_bitmap("rgb", data, width, height)
            self._render_mode = "argb" if use_argb else "mask"
            x11.XMapRaised(dpy, win)
            x11.XSync(dpy, 0)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            try:
                for ent in list(image_cache.values()):
                    try:
                        ct.cast(ent[0], ct.POINTER(XImageHdr)).contents.data = None
                        x11.XDestroyImage(ent[0])
                    except Exception:
                        pass
                image_cache.clear()
                if gc and dpy:
                    x11.XFreeGC(dpy, gc)
                if win and dpy:
                    x11.XDestroyWindow(dpy, win)
                if cmap and dpy:
                    x11.XFreeColormap(dpy, cmap)
                if dpy and x11:
                    x11.XCloseDisplay(dpy)
            except Exception:
                pass
            self._ready.set()
            with self._lock:
                self._started = False
            return

        self._ready.set()
        interval = 1.0 / self.fps
        shown = True
        last_geom = (ox, oy, width, height)
        last_data = data
        last_rects = rects
        last_raise = time.monotonic()
        try:
            while not self._stop_evt.is_set():
                t0 = time.monotonic()
                _query_pointer()
                frame = self.machine.tick(t0)
                with self._lock:
                    self._last_frame = frame
                    self._latest_frame = frame
                    hidden = self._hidden
                try:
                    if hidden and shown:
                        x11.XUnmapWindow(dpy, win)
                        x11.XFlush(dpy)
                        shown = False
                        last_data = None
                    elif not hidden and not shown:
                        x11.XMapRaised(dpy, win)
                        x11.XFlush(dpy)
                        shown = True
                        last_data = None
                    if not hidden:
                        layout = layout_cursor_frame(
                            frame, measure, hotspot_y=self.hotspot[1])
                        width, height, fx, fy, ox, oy = _geometry(
                            frame, layout)
                        geom = (ox, oy, width, height)
                        geom_changed = geom != last_geom
                        if geom_changed:
                            x11.XMoveResizeWindow(
                                dpy, win, ox, oy, width, height)
                            last_geom = geom
                        img = render_cursor_image(
                            frame, layout, ox, oy, fx, fy)
                        if use_argb:
                            data = image_to_argb_bytes(img)
                            if data != last_data:
                                _put_bitmap("argb", data, width, height)
                                last_data = data
                        else:
                            data = image_to_rgb24_bytes(img)
                            rects = image_mask_rects(img)
                            if rects != last_rects or geom_changed:
                                _combine_shape(self._SHAPE_BOUNDING, rects)
                                last_rects = rects
                            if data != last_data:
                                _put_bitmap("rgb", data, width, height)
                                last_data = data
                        x11.XFlush(dpy)
                        if t0 - last_raise > 0.5:
                            x11.XRaiseWindow(dpy, win)
                            last_raise = t0
                except Exception:
                    pass  # never let a paint error kill the overlay loop
                self._wake.clear()
                remaining = interval - (time.monotonic() - t0)
                if remaining > 0:
                    self._wake.wait(remaining)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
        finally:
            try:
                for ent in list(image_cache.values()):
                    try:
                        ct.cast(ent[0], ct.POINTER(XImageHdr)).contents.data = None
                        x11.XDestroyImage(ent[0])
                    except Exception:
                        pass
                image_cache.clear()
            except Exception:
                pass
            try:
                if cursor_hidden and xfixes is not None and dpy and root:
                    xfixes.XFixesShowCursor(dpy, root)
                    x11.XFlush(dpy)
            except Exception:
                pass
            try:
                if gc and dpy:
                    x11.XFreeGC(dpy, gc)
                if win and dpy:
                    x11.XDestroyWindow(dpy, win)
                if cmap and dpy:
                    x11.XFreeColormap(dpy, cmap)
                if dpy and x11:
                    x11.XCloseDisplay(dpy)
            except Exception:
                pass
            with self._lock:
                self._started = False
            self._ready.set()

_x11_available_cache: dict[str, bool] = {}


def _x11_libs_available() -> bool:
    if "ok" in _x11_available_cache:
        return _x11_available_cache["ok"]
    ok = False
    try:
        import ctypes
        ct = ctypes
        for name in ("libX11.so.6", "libX11.so"):
            try:
                ct.CDLL(name)
                break
            except OSError:
                continue
        else:
            raise OSError("libX11 missing")
        for name in ("libXext.so.6", "libXext.so"):
            try:
                ct.CDLL(name)
                break
            except OSError:
                continue
        else:
            raise OSError("libXext missing")
        ok = True
    except Exception:
        ok = False
    _x11_available_cache["ok"] = ok
    return ok


# ---------------------------------------------------------------------------
# Factory / capability detection
# ---------------------------------------------------------------------------

_DISABLED_VALUES = {"0", "false", "off", "no", "disable", "disabled"}
_ENABLED_VALUES = {"auto", "1", "true", "on", "yes", "enable", "enabled"}


def cursor_overlay_status(env=None, renderer: str = "auto") -> dict:
    env = os.environ if env is None else env
    renderer = (renderer or "auto").lower()
    if renderer == "system":
        renderer = "x11"
    display = env.get("DISPLAY") or ""
    wayland = env.get("WAYLAND_DISPLAY") or ""
    env_flag = str(env.get("OPENSKYDIVE_CURSOR_OVERLAY", "")).strip().lower()
    no_flag = str(env.get("OPENSKYDIVE_NO_CURSOR_OVERLAY", "")).strip().lower()
    disabled = env_flag in _DISABLED_VALUES or \
        no_flag in ("1", "true", "yes", "on")
    tk_ok = False
    if not disabled and renderer == "tk":
        try:
            import tkinter  # noqa: F401
            tk_ok = True
        except Exception:
            tk_ok = False
    x11_ok = False
    if not disabled and display and renderer != "tk":
        x11_ok = _x11_libs_available()
    available = False
    reason = ""
    chosen = "headless"
    if disabled:
        reason = "disabled by environment"
    elif renderer == "headless":
        reason = "headless renderer requested"
    elif not display:
        reason = "no DISPLAY (headless)"
    elif wayland and renderer == "auto":
        reason = "Wayland session: global overlay positioning unsupported"
    elif renderer == "tk":
        if not tk_ok:
            reason = "tkinter unavailable"
        else:
            available = True
            chosen = "tk"
            reason = "X11 display available (Tk)"
    elif not x11_ok:
        reason = "libX11/libXext unavailable"
    else:
        available = True
        chosen = "x11"
        reason = "X11 display available"
    return {
        "available": available,
        "renderer": chosen,
        "display": display,
        "wayland": bool(wayland),
        "tkinter": tk_ok,
        "x11": x11_ok,
        "disabled": disabled,
        "reason": reason,
    }


def cursor_overlay_available(env=None, renderer: str = "auto") -> bool:
    return bool(cursor_overlay_status(env, renderer)["available"])


def _parse_enabled(enabled) -> bool:
    if isinstance(enabled, str):
        v = enabled.strip().lower()
        if v in _DISABLED_VALUES or v == "headless":
            return False
        return True
    return bool(enabled)


def create_cursor_overlay(enabled=True,
                          renderer: str = "auto",
                          fps: int = DEFAULT_FPS,
                          state_machine: CursorStateMachine | None = None,
                          env=None, **kwargs) -> CursorOverlay:
    """Create and start the best available cursor overlay.

    Selection:
    - ``enabled`` false/``"0"``/``"off"`` / env disable -> headless.
    - Wayland / no DISPLAY / missing libs -> headless (documented).
    - X11 -> SystemCursorOverlay (pure ctypes); if start/shape fails ->
      headless with the error note, so the desktop is never blocked.
    - ``renderer="tk"`` selects TkCursorOverlay; ``"headless"`` forces
      headless; ``"system"``/``"x11"`` selects SystemCursorOverlay.
    """
    env_map = os.environ if env is None else env
    env_flag = str(env_map.get("OPENSKYDIVE_CURSOR_OVERLAY", "")).strip().lower()
    if (renderer or "auto").lower() == "auto":
        if env_flag in ("tk",):
            renderer = "tk"
        elif env_flag in ("x11", "system"):
            renderer = "x11"
        elif env_flag == "headless":
            renderer = "headless"
    machine = state_machine or CursorStateMachine()

    def _headless(note: str) -> HeadlessCursorOverlay:
        ov = HeadlessCursorOverlay(
            state_machine=machine, fps=fps, note=note)
        ov.start()
        return ov

    if not _parse_enabled(enabled):
        return _headless("disabled (headless)")

    renderer_l = (renderer or "auto").lower()
    if renderer_l == "system":
        renderer_l = "x11"
    if renderer_l == "headless":
        return _headless("headless renderer requested")

    st = cursor_overlay_status(env_map, renderer_l)
    if not st["available"]:
        return _headless(f"headless fallback: {st['reason']}")

    old_display = os.environ.get("DISPLAY")
    injected = env_map is not os.environ
    try:
        if injected and st["display"]:
            os.environ["DISPLAY"] = st["display"]
        require_ct = kwargs.pop("require_click_through", True)
        track_pointer = (bool(kwargs.pop("track_pointer", False))
                         or _env_track_pointer(env_map))
        if st["renderer"] == "tk":
            overlay = TkCursorOverlay(
                state_machine=machine, fps=fps,
                require_click_through=require_ct,
                track_pointer=track_pointer)
        else:
            overlay = SystemCursorOverlay(
                state_machine=machine, fps=fps,
                require_click_through=require_ct,
                track_pointer=track_pointer)
        overlay.start()
        return overlay
    except Exception as exc:
        return _headless(f"headless fallback: {exc}")
    finally:
        if injected:
            if old_display is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = old_display


resolve_cursor_overlay = create_cursor_overlay
