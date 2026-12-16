"""Persistent floating status widget (Skydive-style): a small
borderless, always-on-top pill that stays visible top-center while
windows switch, pulses while work is busy/listening, shows status
text inside itself, and can be dragged anywhere by the user.

Standalone GUI mode creates one (see gui._make_floating_widget);
embedded/hosted mode deliberately does not — the host owns placement
and the mainloop there, and a second always-on-top toplevel would
escape the host layout. TkOverlay (the non-GUI overlay path) creates
its own instance as a child of the overlay root. The standalone-GUI
path forces the headless overlay (cli.py), so the two instances are
in separate modes and never fight over the screen.

Geometry constants (design):
- TOP_PAD = 14px below the top edge (not flush), per spec.
- Height 36px; width grows with the status text (200px min, 380px
  max, ~7px/char estimate at 10pt) and the pill re-centers while it
  has not been user-dragged.
- 5 mini bars, max height 16px, heights from a phase counter
  advanced by tick() (sinusoidal bounce, phase offset per bar).
  Idle: bars collapse to 2px stubs with a calm green dot.
  Busy/listening: amber dot (pulsing radius) + bouncing bars;
  listening level scales the bounce amplitude (floored at
  LISTEN_LEVEL_FLOOR so a persistent level of 0.0 still animates).
  Error text: red dot.

Everything is canvas-drawn (no raster assets needed). Tk is imported
lazily (or injected via `tk=`) so headless imports/tests never
require a display — tests pass a fake Tk module.
"""
from __future__ import annotations

import math

TOP_PAD = 14
WIDGET_HEIGHT = 36
MIN_WIDTH = 200
MAX_WIDTH = 380
BAR_COUNT = 5
BAR_WIDTH = 4
BAR_GAP = 3
BAR_MAX_H = 16
CHAR_W_EST = 7
# Persistent-listening idle floor: with level 0.0 (between audio
# steps) the bars still bounce at this effective level instead of
# collapsing, so the pill reads as alive-but-quiet.
LISTEN_LEVEL_FLOOR = 0.15

_BG = "#111827"
_EDGE = "#2B3A55"
_TEXT = "#F3F4F6"
_IDLE_DOT = "#34D399"
_ACTIVE_DOT = "#FBBF24"
_ERROR_DOT = "#F87171"
_BAR_ACTIVE = "#FBBF24"
_BAR_IDLE = "#475569"
_DOT_CX = 16
_TEXT_X = 28


def top_center_origin(screen_w: int, width: int, top_pad: int = TOP_PAD):
    """(x, y) placing a `width`-wide widget top-center, `top_pad`
    below the top edge; x clamps at 0 on screens narrower than the
    widget."""
    return (max(0, (int(screen_w) - int(width)) // 2), int(top_pad))


def width_for_text(text: str) -> int:
    """Estimated pill width for `text`: dot + text + bars + padding,
    clamped to [MIN_WIDTH, MAX_WIDTH]."""
    needed = _TEXT_X + int(len(text or "")) * CHAR_W_EST + 48
    return max(MIN_WIDTH, min(MAX_WIDTH, needed))


def dot_color(text: str, busy: bool = False, level=None) -> str:
    """Status-dot colour by state: red for error text, amber while
    busy or listening (level is not None), calm green when idle."""
    if "error" in (text or "").lower():
        return _ERROR_DOT
    if busy or level is not None:
        return _ACTIVE_DOT
    return _IDLE_DOT


def _clamp_level(level) -> float:
    try:
        return max(0.0, min(1.0, float(level)))
    except (TypeError, ValueError):
        return 0.0


def bar_heights(phase: int, *, busy: bool = False, level=None,
                count: int = BAR_COUNT) -> list[int]:
    """Mini-bar heights for a tick phase: calm 2px stubs when idle;
    a sinusoidal bounce (per-bar phase offset) while busy, scaled
    down by the listening level when listening."""
    if level is not None:
        amp = 0.3 + 0.7 * max(_clamp_level(level), LISTEN_LEVEL_FLOOR)
    elif busy:
        amp = 1.0
    else:
        return [2] * count
    heights = []
    for i in range(count):
        wave = 0.5 + 0.5 * math.sin(phase * 0.9 + i * 1.1)
        h = round(3 + (BAR_MAX_H - 3) * amp * wave)
        heights.append(max(2, int(h)))
    return heights


class FloatingStatusWidget:
    """Borderless always-on-top status pill (see module docstring).

    API: set_status(text, busy=False, level=None), tick() (advance
    the animation phase + redraw; cheap canvas coords updates),
    show() (re-center unless user-dragged, else clamp on-screen),
    close(). Dragging: press+motion on the canvas moves the pill
    with the pointer offset; the first real drag sets user_moved
    and recentering stops from then on.
    """

    def __init__(self, root, tk=None):
        if tk is None:
            import tkinter as tk
        self._tk = tk
        self.text = "● Ready"
        self.busy = False
        self.level = None
        self.phase = 0
        self.user_moved = False
        self.closed = False
        self._drag_offset = (0, 0)
        self.height = WIDGET_HEIGHT
        self.width = width_for_text(self.text)
        self._x = self._y = 0
        self._screen_w, self._screen_h = 1920, 1080  # refreshed below

        self.top = tk.Toplevel(root)
        try:
            self.top.overrideredirect(True)
        except Exception:
            pass
        try:
            self.top.attributes("-topmost", True)
        except Exception:
            pass
        try:
            self.top.configure(bg=_BG)
        except Exception:
            pass
        self._screen_w, self._screen_h = self._screen_size()

        self.canvas = tk.Canvas(
            self.top, width=self.width, height=self.height, bg=_BG,
            highlightthickness=0, cursor="hand2")
        try:
            self.canvas.pack(fill="both", expand=True)
        except Exception:
            pass
        cy = self.height / 2.0
        self._bg_item = self.canvas.create_rectangle(
            1, 1, self.width - 1, self.height - 1,
            fill=_BG, outline=_EDGE, width=1)
        self._dot = self.canvas.create_oval(
            _DOT_CX - 5, cy - 5, _DOT_CX + 5, cy + 5,
            fill=_IDLE_DOT, outline="")
        self._text_item = self.canvas.create_text(
            _TEXT_X, cy, anchor="w", fill=_TEXT, text=self.text,
            font=("DejaVu Sans", 10))
        self._bar_items = [
            self.canvas.create_rectangle(
                self._bar_x(i), cy - 1, self._bar_x(i) + BAR_WIDTH, cy + 1,
                fill=_BAR_IDLE, outline="")
            for i in range(BAR_COUNT)
        ]
        for widget in (self.canvas, self.top):
            try:
                widget.bind("<ButtonPress-1>", self._on_press)
                widget.bind("<B1-Motion>", self._on_motion)
            except Exception:
                pass
        x, y = top_center_origin(self._screen_w, self.width)
        self._apply_geometry(x, y)
        self._redraw()

    # -- geometry -------------------------------------------------------
    def _screen_size(self):
        try:
            return (int(self.top.winfo_screenwidth()),
                    int(self.top.winfo_screenheight()))
        except Exception:
            return (self._screen_w, self._screen_h)

    def _bar_x(self, i: int) -> int:
        area = BAR_COUNT * BAR_WIDTH + (BAR_COUNT - 1) * BAR_GAP
        return self.width - 12 - area + i * (BAR_WIDTH + BAR_GAP)

    def _apply_geometry(self, x: int, y: int) -> None:
        self._x, self._y = int(x), int(y)
        try:
            self.top.geometry(
                f"{self.width}x{self.height}+{self._x}+{self._y}")
        except Exception:
            pass

    def recenter(self) -> None:
        """Snap back to top-center (no-op after a user drag)."""
        if self.closed or self.user_moved:
            return
        self._screen_w, self._screen_h = self._screen_size()
        x, y = top_center_origin(self._screen_w, self.width)
        self._apply_geometry(x, y)

    def show(self) -> None:
        """Re-assert topmost; re-center if never dragged, else clamp
        the user position back onto the screen."""
        if self.closed:
            return
        try:
            self.top.attributes("-topmost", True)
        except Exception:
            pass
        try:
            self.top.lift()
        except Exception:
            pass
        if not self.user_moved:
            self.recenter()
            return
        self._screen_w, self._screen_h = self._screen_size()
        x = min(max(self._x, 0), max(0, self._screen_w - self.width))
        y = min(max(self._y, 0), max(0, self._screen_h - self.height))
        if (x, y) != (self._x, self._y):
            self._apply_geometry(x, y)

    # -- state / drawing --------------------------------------------------
    def set_status(self, text, busy=False, level=None) -> None:
        if self.closed:
            return
        self.text = str(text or "")
        self.busy = bool(busy)
        self.level = None if level is None else _clamp_level(level)
        try:
            self.canvas.itemconfig(self._text_item, text=self.text)
        except Exception:
            pass
        new_width = width_for_text(self.text)
        if new_width != self.width:
            self.width = new_width
            try:
                self.canvas.config(width=self.width, height=self.height)
            except Exception:
                pass
            if self.user_moved:
                self._apply_geometry(self._x, self._y)
            else:
                self.recenter()
        self._redraw()

    def tick(self) -> None:
        """Advance the animation phase by one step and redraw the
        bars/dot (cheap: a handful of canvas coords/itemconfig)."""
        if self.closed:
            return
        self.phase += 1
        self._redraw()

    def _redraw(self) -> None:
        if self.closed:
            return
        cy = self.height / 2.0
        active = self.busy or self.level is not None
        try:
            self.canvas.coords(self._bg_item, 1, 1,
                               self.width - 1, self.height - 1)
            radius = 5
            if active:
                radius = 5 + int(round(1.5 * math.sin(self.phase * 0.9)))
            self.canvas.coords(
                self._dot, _DOT_CX - radius, cy - radius,
                _DOT_CX + radius, cy + radius)
            self.canvas.itemconfig(
                self._dot,
                fill=dot_color(self.text, self.busy, self.level))
            heights = bar_heights(self.phase, busy=self.busy,
                                  level=self.level)
            bar_fill = _BAR_ACTIVE if active else _BAR_IDLE
            for i, (item, h) in enumerate(zip(self._bar_items, heights)):
                bx = self._bar_x(i)
                self.canvas.coords(item, bx, cy - h / 2.0,
                                   bx + BAR_WIDTH, cy + h / 2.0)
                self.canvas.itemconfig(item, fill=bar_fill)
        except Exception:
            pass

    # -- dragging ---------------------------------------------------------
    def _on_press(self, event) -> None:
        if self.closed:
            return
        try:
            self._drag_offset = (int(event.x_root) - self._x,
                                 int(event.y_root) - self._y)
        except Exception:
            self._drag_offset = (0, 0)

    def _on_motion(self, event) -> None:
        if self.closed:
            return
        try:
            dx, dy = self._drag_offset
            x = int(event.x_root) - dx
            y = int(event.y_root) - dy
        except Exception:
            return
        self._screen_w, self._screen_h = self._screen_size()
        # Keep most of the pill reachable on-screen while dragging.
        x = min(max(x, -self.width + 48), max(0, self._screen_w - 48))
        y = min(max(y, 0), max(0, self._screen_h - 24))
        self.user_moved = True
        self._apply_geometry(x, y)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.top.destroy()
        except Exception:
            pass
