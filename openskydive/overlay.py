"""On-screen overlay (Skydive parity F5/F6/F7): annotations, on-screen
text, and a stop button — drawn over the desktop where a display allows,
recorded as events headless."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading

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


class HeadlessOverlay:
    name = "headless"

    def __init__(self, echo: bool = False):
        self.events: list[dict] = []
        self.echo = echo
        self._lock = threading.Lock()
        self.style: dict = {}

    def _emit(self, kind: str, **data) -> None:
        with self._lock:
            self.events.append({"kind": kind, **data})
        if self.echo:
            print(f"[overlay:{kind}] {data}")

    def show_text(self, text: str) -> None:
        self._emit("overlay_text", text=text)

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


class TkOverlay:
    """Transparent-ish always-on-top Tk window with canvas + STOP button.

    Requires tkinter and an X11/Wayland-XWayland display; construction
    fails with BackendUnavailable otherwise so callers can fall back.
    Tk objects must live in the thread that created them (Tcl apartment
    rule — a worker-thread mainloop raises RuntimeError, found by live
    Xvfb test), so this overlay draws synchronously and `pump()`s via
    ``update_idletasks``; the session calls it once per step.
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
        self._last_text = ""
        self.root = tk.Tk()
        self.root.title("OpenSkydive")
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.92)
        except Exception:
            pass
        self.canvas = tk.Canvas(self.root, width=640, height=120, bg=bg,
                                highlightthickness=0)
        self.canvas.pack()
        stop = tk.Button(self.root, text="■ Stop OpenSkydive (Esc Esc)",
                         command=self.on_stop, bg="#b91c1c", fg="white")
        stop.pack(fill="x")
        self._stop_button = stop
        self.pump()

    def pump(self) -> None:
        try:
            self.root.update_idletasks()
            self.root.update()
        except Exception:
            pass

    def show_text(self, text: str) -> None:
        self._last_text = text[:120]
        self.canvas.delete("all")
        self.canvas.create_text(12, 24, anchor="nw", fill=self.fg,
                                text=self._last_text,
                                font=("TkDefaultFont", self._font_size))
        self.pump()

    def set_style(self, bg=None, fg=None, font_size=None) -> None:
        if bg is not None:
            self.bg = _validate_color(bg)
            self.canvas.config(bg=self.bg)
        if fg is not None:
            self.fg = _validate_color(fg)
        if font_size is not None:
            self._font_size = _validate_font_size(font_size)
        if self._last_text:
            self.canvas.delete("all")
            self.canvas.create_text(12, 24, anchor="nw", fill=self.fg,
                                    text=self._last_text,
                                    font=("TkDefaultFont", self._font_size))
        self.pump()

    def annotate(self, x: int, y: int, radius: int = 28, label: str = "") -> None:
        self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                outline="#facc15", width=4)
        if label:
            self.canvas.create_text(x, y - radius - 10, fill="#facc15", text=label)
        self.pump()

    def close(self) -> None:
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
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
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
