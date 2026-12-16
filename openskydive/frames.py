"""Continuous frame-stream perception (Skydive parity F1).

A producer thread streams frames into a *latest-only* buffer: the planner
always sees the newest frame, including frames that arrived while actions
were running — the published Skydive design, instead of the classic
screenshot → act → screenshot loop.

Frames live in memory only. Nothing here writes frames to disk; the one
exception is a transient capture temp file used by external screenshot
tools, which is deleted immediately after reading.
"""
from __future__ import annotations

import logging
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Mapping

from . import logging_utils as _logging_utils
from .privacy import (
    DEFAULT_PADDING, NO_COMPOSITE_DAMAGE_MESSAGE, NO_COMPOSITE_OR_DAMAGE,
    NO_TARGET_PIXELS, PRIVATE_NEEDS_TARGET, WINDOW_OUTSIDE_PLAN,
    CaptureScope, FrameGuard, NoTargetWindow, PaintTracker, TargetBinding,
    binding_from_any, black_canvas, paste_rgb, plan_capture,
    region_clip_for_rect,
)




_LOG_TEXT_LIMIT = 300


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_text(value: Any, limit: int = _LOG_TEXT_LIMIT) -> str:
    try:
        return _logging_utils.redact(str(value))[:limit]
    except Exception:
        return "<unprintable>"


def _log_capture(event: str, data: dict | None = None, *,
                 level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "capture", event, data or {}, level=level, component="frames")
    except Exception:
        pass


class BackendUnavailable(RuntimeError):
    """Raised when a display backend cannot run in this environment."""


@dataclass(frozen=True)
class Frame:
    seq: int
    timestamp: float
    width: int
    height: int
    source: str
    pixels: bytes | None = None        # raw RGB24, synthetic source
    encoded: bytes | None = None       # PNG bytes, tool sources
    captured: float | None = None      # wall-clock capture time (optional)
    owner: Any = None                  # TargetBinding/dict for Private mode


def detect_display_server(env=None) -> str:
    """Return ``"wayland"``, ``"x11"`` or ``"none"`` from session env.

    Wayland wins when both are present (XWayland sessions export DISPLAY too,
    but X11 capture there sees only X clients).  Accepts a mapping, an env-like
    object or a callable ``env(key) -> value``; defaults to ``os.environ``.
    """
    def get(key: str):
        if env is None:
            return os.environ.get(key)
        if callable(env):
            try:
                return env(key)
            except Exception:
                return None
        getter = getattr(env, "get", None)
        if callable(getter):
            return getter(key)
        return getattr(env, key, None)

    session_type = str(get("XDG_SESSION_TYPE") or "").strip().lower()
    wayland_display = get("WAYLAND_DISPLAY")
    display = get("DISPLAY")
    if session_type == "wayland" or (
            isinstance(wayland_display, str) and wayland_display.strip()):
        server = "wayland"
    elif session_type == "x11" or (
            isinstance(display, str) and display.strip()):
        server = "x11"
    else:
        server = "none"
    _log_capture(
        "display_detected",
        {
            "server": server,
            "wayland_display": bool(
                isinstance(wayland_display, str) and wayland_display.strip()),
            "display": bool(isinstance(display, str) and display.strip()),
            "session_type": session_type,
        },
        level=logging.DEBUG,
    )
    return server


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    """Minimal stdlib PNG encoder for RGB24 pixels."""
    if len(rgb) != width * height * 3:
        raise ValueError("pixel buffer size does not match dimensions")

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + rgb[y * width * 3:(y + 1) * width * 3]
                   for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def bgra_to_rgb(bgra: bytes, width: int, height: int) -> bytes:
    """Fast BGRA->RGB deinterleave via slice assignment (C-speed)."""
    expected = width * height * 4
    if len(bgra) < expected:
        raise ValueError("BGRA buffer smaller than width*height*4")
    rgb = bytearray(width * height * 3)
    rgb[0::3] = bgra[2:expected:4]
    rgb[1::3] = bgra[1:expected:4]
    rgb[2::3] = bgra[0:expected:4]
    return bytes(rgb)


def frame_png(frame: Frame) -> bytes:
    if frame.encoded:
        return frame.encoded
    if frame.pixels is None:
        raise ValueError("frame has neither pixels nor encoded image")
    return encode_png(frame.width, frame.height, frame.pixels)


class LatestFrameBuffer:
    """Thread-safe latest-only frame slot (continuous feed semantics)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._frame: Frame | None = None
        self.produced = 0
        self.consumed = 0

    def put(self, frame: Frame) -> None:
        with self._cond:
            self._frame = frame
            self.produced += 1
            self._cond.notify_all()

    def get_latest(self, timeout: float = 1.0) -> Frame | None:
        with self._cond:
            if self._frame is None:
                self._cond.wait(timeout)
            if self._frame is not None:
                self.consumed += 1
                return self._frame
            return None

    def get_newer_than(self, seq: int, timeout: float = 0.5) -> Frame | None:
        """Wait for a frame newer than `seq` (the live feed advancing).

        Returns the newest frame once one arrives, or None on timeout —
        callers then typically fall back to get_latest().
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._frame is not None and self._frame.seq <= seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            if self._frame is not None and self._frame.seq > seq:
                self.consumed += 1
                return self._frame
            return None

    @property
    def skipped(self) -> int:
        return max(0, self.produced - self.consumed)


class SyntheticFrameSource:
    """Headless generated desktop: gradient + a moving box. No display needed."""

    name = "synthetic"

    def __init__(self, width: int = 320, height: int = 200) -> None:
        self.width, self.height = width, height
        self._bg = self._render_background()

    def _render_background(self) -> bytes:
        """Gradient cached once; grab() copies it and stamps only the box.
        (Was a full per-pixel Python loop per frame: ~19 ms/frame at
        320x200; pixel-identical output, measured in benchmark loop.)"""
        w, h = self.width, self.height
        rows = []
        for y in range(h):
            row = bytearray(w * 3)
            g = (y * 255) // h
            for x in range(w):
                i = x * 3
                row[i] = (x * 255) // w
                row[i + 1] = g
                row[i + 2] = 128
            rows.append(bytes(row))
        return b"".join(rows)

    def grab(self, seq: int) -> Frame:
        w, h = self.width, self.height
        px = bytearray(self._bg)
        box_x = (seq * 7) % max(1, w - 41)
        box_w = max(0, min(40, w - box_x))
        if box_w and h > 10:
            band = b"\xff" * (box_w * 3)
            for y in range(10, min(30, h)):
                start = (y * w + box_x) * 3
                px[start:start + len(band)] = band
        now = time.monotonic()
        return Frame(seq=seq, timestamp=now, width=w, height=h,
                     source=self.name, pixels=bytes(px), captured=now)


class ToolFrameSource:
    """Capture via an external screenshot tool (scrot/maim/grim/import)."""

    def __init__(self, argv_template: list[str], name: str) -> None:
        self.argv_template = argv_template
        self.name = name

    def grab(self, seq: int) -> Frame:
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        os.unlink(path)  # tools like scrot refuse to overwrite an existing file
        tmp = type("T", (), {"name": path})()
        try:
            argv = [a.replace("{out}", tmp.name) for a in self.argv_template]
            subprocess.run(argv, check=True, capture_output=True, timeout=10)
            with open(tmp.name, "rb") as fh:
                data = fh.read()
            if not data:
                raise BackendUnavailable(f"{self.name} produced an empty capture")
            now = time.monotonic()
            return Frame(seq=seq, timestamp=now, width=0, height=0,
                         source=self.name, encoded=data, captured=now)
        finally:
            try:
                os.unlink(tmp.name)  # transient only, never retained
            except OSError:
                pass


def _first_tool(candidates: list[list[str]]) -> ToolFrameSource | None:
    for argv in candidates:
        if shutil.which(argv[0]):
            return ToolFrameSource(argv, argv[0])
    return None


class XlibFrameSource:
    """In-process X11 capture via libX11 XGetImage (no subprocess).

    Preferred X11 path: ~ms per grab vs hundreds of ms spawning
    scrot per frame. Falls back to ToolFrameSource by the caller when
    libX11/DISPLAY is unavailable (OPENSKYDIVE_X11_CAPTURE=tool forces
    the tool path). Assumes 24/32bpp ZPixmap BGRA layout (Xvfb/Xorg
    default depth-24 visuals); other depths raise BackendUnavailable
    so the tool fallback can take over."""

    name = "xlib-xgetimage"

    def __init__(self, screen_index: int | None = None):
        import ctypes
        if screen_index is None:
            raw = os.environ.get("OPENSKYDIVE_X11_SCREEN", "0")
            try:
                screen_index = int(raw)
            except ValueError as exc:
                raise BackendUnavailable(
                    f"invalid OPENSKYDIVE_X11_SCREEN: {raw!r}") from exc
        self._screen_index = screen_index
        self._ctypes = ctypes
        # Prefer the runtime soname: plain "libX11.so" exists only when
        # libx11-dev is installed, so on stock systems the in-process
        # capture silently fell through to external screenshot tools.
        self._x11 = None
        _last_exc = None
        for _soname in ("libX11.so.6", "libX11.so"):
            try:
                self._x11 = ctypes.CDLL(_soname)
                break
            except OSError as exc:
                _last_exc = exc
        if self._x11 is None:
            raise BackendUnavailable(
                f"libX11 not loadable ({_last_exc})") from _last_exc
        self._dpy = None

    def _open(self):
        ctypes = self._ctypes
        x11 = self._x11
        try:
            x11.XInitThreads()
        except Exception:
            pass
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XGetGeometry.restype = ctypes.c_int
        x11.XGetGeometry.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        x11.XGetImage.restype = ctypes.c_void_p
        x11.XGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
        x11.XDestroyImage.argtypes = [ctypes.c_void_p]
        self._dpy = x11.XOpenDisplay(None)
        if not self._dpy:
            raise BackendUnavailable("XOpenDisplay failed for Xlib capture")
        return self._dpy

    def grab(self, seq: int) -> Frame:
        ctypes = self._ctypes
        x11 = self._x11
        dpy = self._dpy or self._open()
        root_ret = ctypes.c_ulong()
        x = ctypes.c_int()
        y = ctypes.c_int()
        w = ctypes.c_uint()
        h = ctypes.c_uint()
        border = ctypes.c_uint()
        depth = ctypes.c_uint()
        x11.XRootWindow.restype = ctypes.c_ulong
        x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XScreenCount.restype = ctypes.c_int
        x11.XScreenCount.argtypes = [ctypes.c_void_p]
        count = x11.XScreenCount(dpy)
        if not 0 <= self._screen_index < count:
            raise BackendUnavailable(
                f"X11 screen {self._screen_index} not available "
                f"({count} screen(s) present)")
        root = x11.XRootWindow(dpy, self._screen_index)
        if not x11.XGetGeometry(dpy, root, ctypes.byref(root_ret),
                                ctypes.byref(x), ctypes.byref(y),
                                ctypes.byref(w), ctypes.byref(h),
                                ctypes.byref(border), ctypes.byref(depth)):
            raise BackendUnavailable("XGetGeometry failed")
        if depth.value not in (24, 32):
            raise BackendUnavailable(
                f"Xlib capture supports depth 24/32 visuals, got {depth.value}; "
                "use the tool capture path")
        ALL_PLANES = ctypes.c_ulong(0xFFFFFFFFFFFFFFFF).value
        ZPIXMAP = 2
        img = x11.XGetImage(dpy, root, 0, 0, w.value, h.value,
                            ALL_PLANES, ZPIXMAP)
        if not img:
            raise BackendUnavailable("XGetImage failed")
        try:
            # XImage layout (LP64): width@0, height@4, xoffset@8,
            # yoffset@12, data*@16.
            data_ptr = ctypes.c_void_p.from_address(img + 16).value
            raw = ctypes.string_at(data_ptr, w.value * h.value * 4)
        finally:
            x11.XDestroyImage(img)
        rgb = bgra_to_rgb(raw, w.value, h.value)
        now = time.monotonic()
        return Frame(seq=seq, timestamp=now, width=w.value, height=h.value,
                     source=self.name, pixels=rgb,
                     encoded=encode_png(w.value, h.value, rgb), captured=now)


class XlibPrivateFrameSource:
    """Private-mode X11 capture via Composite + Damage (target windows only).

    Capability check is real (libX11/libXcomposite/libXdamage, Composite
    >= 0.4, Damage >= 1.1); any missing library/extension fails closed with
    :class:`BackendUnavailable` and never falls back to root XGetImage or an
    external screenshot tool.  Each target window is redirected, given a
    named pixmap, pasted onto a black canvas only inside the target's planned
    keep rects, and unredirected on close.  Frames carry the bound target as
    ``owner``.
    """

    name = "xlib-composite-private"

    def __init__(
        self,
        binding: Any = None,
        target: Any = None,
        window_id: int | None = None,
        screen_index: int | None = None,
        display_name: str | None = None,
    ) -> None:
        import ctypes
        raw = binding if binding is not None else target
        self.binding = binding_from_any(raw) if raw is not None else None
        self.target = self.binding
        if self.binding is not None and window_id is None:
            window_id = self.binding.window_id
        self.window_id = (int(window_id) if window_id is not None else None)
        if screen_index is None:
            raw_screen = os.environ.get("OPENSKYDIVE_X11_SCREEN", "0")
            try:
                screen_index = int(raw_screen)
            except ValueError as exc:
                raise BackendUnavailable(
                    f"invalid OPENSKYDIVE_X11_SCREEN: {raw_screen!r}") from exc
        self._screen_index = int(screen_index)
        self._display_name = display_name
        self._ctypes = ctypes
        self._x11 = self._load_library(("libX11.so.6", "libX11.so"))
        self._xcomposite = self._load_library(
            ("libXcomposite.so.1", "libXcomposite.so"))
        self._xdamage = self._load_library(
            ("libXdamage.so.1", "libXdamage.so"))
        if not self._x11 or not self._xcomposite or not self._xdamage:
            _log_capture(
                "private_capability",
                {
                    "ok": False,
                    "reason": "missing composite/damage libraries",
                    "libraries": {
                        "libX11": bool(self._x11),
                        "libXcomposite": bool(self._xcomposite),
                        "libXdamage": bool(self._xdamage),
                    },
                    "error": _safe_text(getattr(self, "_last_load_error", "") or ""),
                },
                level=logging.INFO,
            )
            raise BackendUnavailable(NO_COMPOSITE_DAMAGE_MESSAGE)
        self._dpy = None
        self._private_ok: bool | None = None
        self._redirected: set[int] = set()
        self._damages: dict[int, int] = {}
        self._damage_event_base: int | None = None
        self._paint = PaintTracker()
        self._error_handler = None

    def _load_library(self, sonames):
        ctypes = self._ctypes
        last_exc = None
        for soname in sonames:
            try:
                return ctypes.CDLL(soname)
            except OSError as exc:
                last_exc = exc
        self._last_load_error = last_exc
        return None

    def _setup_prototypes(self) -> None:
        ctypes = self._ctypes
        x11, xc, xd = self._x11, self._xcomposite, self._xdamage
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XInitThreads.restype = ctypes.c_int
        x11.XDefaultScreen.restype = ctypes.c_int
        x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x11.XRootWindow.restype = ctypes.c_ulong
        x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XGetGeometry.restype = ctypes.c_int
        x11.XGetGeometry.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        x11.XTranslateCoordinates.restype = ctypes.c_int
        x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int,
            ctypes.c_int, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong)]
        x11.XQueryTree.restype = ctypes.c_int
        x11.XQueryTree.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint)]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XGetWindowProperty.restype = ctypes.c_int
        x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
            ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p)]
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XGetImage.restype = ctypes.c_void_p
        x11.XGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
        x11.XDestroyImage.argtypes = [ctypes.c_void_p]
        x11.XFreePixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XQueryExtension.restype = ctypes.c_int
        x11.XQueryExtension.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        x11.XSync.restype = ctypes.c_int
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XPending.restype = ctypes.c_int
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XNextEvent.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        x11.XClearArea.restype = ctypes.c_int
        x11.XClearArea.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_int]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XSetErrorHandler.argtypes = [ctypes.c_void_p]
        xc.XCompositeQueryVersion.restype = ctypes.c_int
        xc.XCompositeQueryVersion.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int)]
        xc.XCompositeRedirectWindow.restype = None
        xc.XCompositeRedirectWindow.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        xc.XCompositeUnredirectWindow.restype = None
        xc.XCompositeUnredirectWindow.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        xc.XCompositeNameWindowPixmap.restype = ctypes.c_ulong
        xc.XCompositeNameWindowPixmap.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong]
        xd.XDamageQueryVersion.restype = ctypes.c_int
        xd.XDamageQueryVersion.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int)]
        xd.XDamageQueryExtension.restype = ctypes.c_int
        xd.XDamageQueryExtension.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int)]
        xd.XDamageCreate.restype = ctypes.c_ulong
        xd.XDamageCreate.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        xd.XDamageDestroy.restype = None
        xd.XDamageDestroy.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xd.XDamageSubtract.restype = None
        xd.XDamageSubtract.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]

    def _install_error_handler(self) -> None:
        if self._error_handler is not None:
            return
        ctypes = self._ctypes
        try:
            handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                            ctypes.c_void_p)
            self._error_handler = handler_type(lambda _dpy, _ev: 0)
            self._x11.XSetErrorHandler(self._error_handler)
        except Exception:
            self._error_handler = None

    def _check_capabilities(self, dpy) -> bool:
        ctypes = self._ctypes

        def fail(reason: str, **extra) -> bool:
            _log_capture(
                "private_capability",
                {"ok": False, "reason": reason, **extra},
                level=logging.INFO,
            )
            return False

        try:
            major_op = ctypes.c_int()
            first_event = ctypes.c_int()
            first_error = ctypes.c_int()
            for ext in (b"Composite", b"DAMAGE"):
                if not self._x11.XQueryExtension(
                        dpy, ext, ctypes.byref(major_op),
                        ctypes.byref(first_event), ctypes.byref(first_error)):
                    return fail(
                        f"missing X extension {ext.decode('ascii', 'replace')}")
            comp_major = ctypes.c_int()
            comp_minor = ctypes.c_int()
            if not self._xcomposite.XCompositeQueryVersion(
                    dpy, ctypes.byref(comp_major), ctypes.byref(comp_minor)):
                return fail("XCompositeQueryVersion failed")
            if (comp_major.value, comp_minor.value) < (0, 4):
                return fail(
                    "XComposite version too old",
                    version=f"{comp_major.value}.{comp_minor.value}",
                    required="0.4")
            dmg_major = ctypes.c_int()
            dmg_minor = ctypes.c_int()
            if not self._xdamage.XDamageQueryVersion(
                    dpy, ctypes.byref(dmg_major), ctypes.byref(dmg_minor)):
                return fail("XDamageQueryVersion failed")
            if (dmg_major.value, dmg_minor.value) < (1, 1):
                return fail(
                    "XDamage version too old",
                    version=f"{dmg_major.value}.{dmg_minor.value}",
                    required="1.1")
            event_base = ctypes.c_int()
            error_base = ctypes.c_int()
            if self._xdamage.XDamageQueryExtension(
                    dpy, ctypes.byref(event_base), ctypes.byref(error_base)):
                self._damage_event_base = event_base.value
            _log_capture(
                "private_capability",
                {
                    "ok": True,
                    "composite_version": f"{comp_major.value}.{comp_minor.value}",
                    "damage_version": f"{dmg_major.value}.{dmg_minor.value}",
                    "damage_event_base": self._damage_event_base,
                },
                level=logging.DEBUG,
            )
            return True
        except Exception as exc:
            return fail("capability check raised", error=_safe_text(exc))

    # Alias kept for callers/tests that use a descriptive name.
    _capabilities_ok = _check_capabilities

    def _open(self):
        ctypes = self._ctypes
        x11 = self._x11
        try:
            x11.XInitThreads()
        except Exception:
            pass
        self._setup_prototypes()
        self._install_error_handler()
        name = (self._display_name.encode("utf-8")
                if isinstance(self._display_name, str) else None)
        dpy = x11.XOpenDisplay(name)
        if not dpy:
            _log_capture(
                "private_open_failed",
                {"reason": "XOpenDisplay failed for Xlib private capture"},
                level=logging.INFO,
            )
            raise BackendUnavailable("XOpenDisplay failed for Xlib private capture")
        self._dpy = dpy
        self._private_ok = self._check_capabilities(dpy)
        if not self._private_ok:
            self.close()
            raise BackendUnavailable(NO_COMPOSITE_DAMAGE_MESSAGE)
        return dpy

    def close(self) -> None:
        dpy = self._dpy
        if dpy:
            for win in list(self._redirected):
                damage = self._damages.pop(win, None)
                if damage:
                    try:
                        self._xdamage.XDamageDestroy(dpy, damage)
                    except Exception:
                        pass
                try:
                    self._xcomposite.XCompositeUnredirectWindow(dpy, win, 0)
                except Exception:
                    pass
            self._redirected.clear()
            try:
                self._x11.XCloseDisplay(dpy)
            except Exception:
                pass
        _log_capture(
            "private_closed",
            {"had_display": bool(dpy), "damages": len(self._damages),
             "redirected": len(self._redirected)},
            level=logging.DEBUG,
        )
        self._dpy = None
        self._private_ok = None
        self._paint = PaintTracker()

    def _geometry(self, dpy, drawable) -> tuple[int, int, int, int, int]:
        ctypes = self._ctypes
        root_ret = ctypes.c_ulong()
        x = ctypes.c_int()
        y = ctypes.c_int()
        w = ctypes.c_uint()
        h = ctypes.c_uint()
        border = ctypes.c_uint()
        depth = ctypes.c_uint()
        if not self._x11.XGetGeometry(
                dpy, drawable, ctypes.byref(root_ret), ctypes.byref(x),
                ctypes.byref(y), ctypes.byref(w), ctypes.byref(h),
                ctypes.byref(border), ctypes.byref(depth)):
            raise BackendUnavailable("XGetGeometry failed")
        return x.value, y.value, w.value, h.value, depth.value

    def _window_pid(self, dpy, win: int) -> int | None:
        ctypes = self._ctypes
        atom = self._x11.XInternAtom(dpy, b"_NET_WM_PID", 1)
        if not atom:
            return None
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop = ctypes.c_void_p()
        status = self._x11.XGetWindowProperty(
            dpy, win, atom, 0, 1, 0, 6, ctypes.byref(actual_type),
            ctypes.byref(actual_format), ctypes.byref(nitems),
            ctypes.byref(bytes_after), ctypes.byref(prop))
        if status != 0 or not prop.value or nitems.value == 0:
            return None
        try:
            value = ctypes.cast(
                prop.value, ctypes.POINTER(ctypes.c_long)).contents.value
            return int(value)
        finally:
            try:
                self._x11.XFree(prop)
            except Exception:
                pass

    def _root(self, dpy) -> tuple[int, int, int]:
        screen = self._x11.XDefaultScreen(dpy)
        root = self._x11.XRootWindow(dpy, screen)
        return screen, root, screen

    def _screen_geometry(self, dpy) -> tuple[int, int]:
        _, root, _ = self._root(dpy)
        _, _, w, h, _ = self._geometry(dpy, root)
        return w, h

    def _target_windows(self, dpy) -> list[dict[str, Any]]:
        """List target windows (window id + root-coordinate rect)."""
        if self.binding is None:
            raise BackendUnavailable(PRIVATE_NEEDS_TARGET)
        _, root, _ = self._root(dpy)
        candidates: list[int] = []
        explicit = (self.window_id if self.window_id is not None
                    else (self.binding.window_id if self.binding else None))
        if explicit is not None:
            candidates = [int(explicit)]
        else:
            pid = int(self.binding.pid) if self.binding is not None else None
            if pid is None:
                raise BackendUnavailable(PRIVATE_NEEDS_TARGET)
            ctypes = self._ctypes
            root_ret = ctypes.c_ulong()
            parent_ret = ctypes.c_ulong()
            children_ptr = ctypes.POINTER(ctypes.c_ulong)()
            nchildren = ctypes.c_uint()
            if self._x11.XQueryTree(
                    dpy, root, ctypes.byref(root_ret),
                    ctypes.byref(parent_ret), ctypes.byref(children_ptr),
                    ctypes.byref(nchildren)):
                try:
                    for i in range(nchildren.value):
                        win = int(children_ptr[i])
                        if self._window_pid(dpy, win) == pid:
                            candidates.append(win)
                finally:
                    if children_ptr:
                        try:
                            self._x11.XFree(children_ptr)
                        except Exception:
                            pass
        out: list[dict[str, Any]] = []
        for win in candidates:
            try:
                _, _, w, h, _ = self._geometry(dpy, win)
            except BackendUnavailable:
                continue
            if w <= 0 or h <= 0:
                continue
            dx = self._ctypes.c_int()
            dy = self._ctypes.c_int()
            child = self._ctypes.c_ulong()
            if not self._x11.XTranslateCoordinates(
                    dpy, win, root, 0, 0, self._ctypes.byref(dx),
                    self._ctypes.byref(dy), self._ctypes.byref(child)):
                continue
            out.append({
                "window_id": win,
                "rect": (dx.value, dy.value, int(w), int(h)),
                "on_screen": True,
            })
        if not out:
            raise BackendUnavailable("no target window")
        return out

    def _redirect_and_damage(self, dpy, win: int, w: int, h: int) -> None:
        if win in self._redirected:
            return
        try:
            self._xcomposite.XCompositeRedirectWindow(dpy, win, 0)
        except Exception as exc:
            _log_capture(
                "private_redirect_failed",
                {"window_id": win, "size": [int(w), int(h)],
                 "error": _safe_text(exc)},
                level=logging.WARNING,
            )
            raise BackendUnavailable(NO_COMPOSITE_OR_DAMAGE) from exc
        self._redirected.add(win)
        _log_capture(
            "private_redirect",
            {"window_id": win, "size": [int(w), int(h)]},
            level=logging.DEBUG,
        )
        self._paint.track(win, (0, 0, int(w), int(h)), (int(w), int(h)))
        try:
            damage = self._xdamage.XDamageCreate(dpy, win, 2)
            if damage:
                self._damages[win] = int(damage)
        except Exception:
            pass
        # Ask the app to repaint its client area after the redirect.
        try:
            self._x11.XClearArea(dpy, win, 0, 0, 0, 0, 1)
        except Exception:
            pass

    def _pump_events(self, dpy) -> None:
        ctypes = self._ctypes
        try:
            self._x11.XSync(dpy, 0)
        except Exception:
            return
        if self._damage_event_base is None:
            return
        try:
            if self._x11.XPending(dpy) <= 0:
                return
        except Exception:
            return

        class XRectangle(ctypes.Structure):
            _fields_ = [
                ("x", ctypes.c_short), ("y", ctypes.c_short),
                ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]

        class XDamageNotifyEvent(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_int),
                ("_pad1", ctypes.c_int),
                ("serial", ctypes.c_ulong),
                ("send_event", ctypes.c_int),
                ("_pad2", ctypes.c_int),
                ("display", ctypes.c_void_p),
                ("drawable", ctypes.c_ulong),
                ("damage", ctypes.c_ulong),
                ("level", ctypes.c_int),
                ("more", ctypes.c_int),
                ("timestamp", ctypes.c_ulong),
                ("area", XRectangle),
                ("geometry", XRectangle),
                ("_pad3", ctypes.c_byte * 112),
            ]

        while True:
            try:
                if self._x11.XPending(dpy) <= 0:
                    break
                raw = (ctypes.c_byte * 192)()
                self._x11.XNextEvent(dpy, ctypes.byref(raw))
                event = ctypes.cast(ctypes.byref(raw),
                                    ctypes.POINTER(XDamageNotifyEvent)).contents
                if event.type == self._damage_event_base:
                    win = int(event.drawable)
                    self._paint.on_damage(win, (
                        int(event.area.x), int(event.area.y),
                        int(event.area.width), int(event.area.height)))
                    try:
                        self._xdamage.XDamageSubtract(
                            dpy, event.damage, 0, 0)
                    except Exception:
                        pass
            except Exception:
                break

    def _read_window_rgb(self, dpy, win: int) -> tuple[bytes, int, int]:
        ctypes = self._ctypes
        pixmap = self._xcomposite.XCompositeNameWindowPixmap(dpy, win)
        if not pixmap:
            raise BackendUnavailable(NO_TARGET_PIXELS)
        try:
            _, _, w, h, depth = self._geometry(dpy, pixmap)
            if depth not in (24, 32):
                raise BackendUnavailable(
                    f"Xlib capture supports depth 24/32 visuals, got {depth}; "
                    "use the tool capture path")
            ALL_PLANES = ctypes.c_ulong(0xFFFFFFFFFFFFFFFF).value
            ZPIXMAP = 2
            img = self._x11.XGetImage(dpy, pixmap, 0, 0, w, h,
                                      ALL_PLANES, ZPIXMAP)
            if not img:
                raise BackendUnavailable(NO_TARGET_PIXELS)
            try:
                data_ptr = ctypes.c_void_p.from_address(img + 16).value
                raw = ctypes.string_at(data_ptr, w * h * 4)
            finally:
                self._x11.XDestroyImage(img)
            return bgra_to_rgb(raw, w, h), w, h
        finally:
            try:
                self._x11.XFreePixmap(dpy, pixmap)
            except Exception:
                pass

    def _compose_private_canvas(
        self,
        canvas_size: tuple[int, int] | list[int],
        windows: list[dict[str, Any]],
        layers: list[tuple[int, bytes | bytearray, int, int]],
    ) -> tuple[int, int, bytes, Any]:
        """Pure plan+canvas stage: paste target window layers onto black."""
        if self.binding is None:
            raise BackendUnavailable(PRIVATE_NEEDS_TARGET)
        try:
            plan = plan_capture(
                canvas_size, windows,
                CaptureScope(binding=self.binding),
                padding=DEFAULT_PADDING)
        except NoTargetWindow as exc:
            raise BackendUnavailable(str(exc)) from exc
        region_w = int(round(plan.region[2]))
        region_h = int(round(plan.region[3]))
        if region_w <= 0 or region_h <= 0:
            raise BackendUnavailable(NO_TARGET_PIXELS)
        canvas = black_canvas(region_w, region_h)
        rects: dict[int, tuple[int, int, int, int]] = {}
        for item in windows:
            if isinstance(item, dict):
                wid = item.get("window_id")
                rect = item.get("rect")
                if wid is not None and rect is not None:
                    rects[int(wid)] = tuple(rect)  # type: ignore[assignment]
        written = 0
        for layer in layers:
            if len(layer) != 4:
                continue
            wid, src, sw, sh = layer
            rect = rects.get(int(wid))
            if rect is None:
                raise BackendUnavailable(WINDOW_OUTSIDE_PLAN)
            clip = region_clip_for_rect(rect, plan)
            if clip is None:
                raise BackendUnavailable(WINDOW_OUTSIDE_PLAN)
            dx = int(round(rect[0] - plan.region[0]))
            dy = int(round(rect[1] - plan.region[1]))
            written += paste_rgb(
                canvas, (region_w, region_h), src, (int(sw), int(sh)),
                (dx, dy), clip)
        if written == 0:
            raise BackendUnavailable(NO_TARGET_PIXELS)
        return region_w, region_h, bytes(canvas), plan

    def grab(self, seq: int) -> Frame:
        if self.binding is None:
            _log_capture(
                "private_refused",
                {"reason": PRIVATE_NEEDS_TARGET, "seq": seq},
                level=logging.INFO,
            )
            raise BackendUnavailable(PRIVATE_NEEDS_TARGET)
        if self._private_ok is False:
            _log_capture(
                "private_refused",
                {"reason": NO_COMPOSITE_OR_DAMAGE, "seq": seq},
                level=logging.INFO,
            )
            raise BackendUnavailable(NO_COMPOSITE_OR_DAMAGE)
        dpy = self._dpy or self._open()
        if not self._private_ok:
            raise BackendUnavailable(NO_COMPOSITE_OR_DAMAGE)
        canvas_size = self._screen_geometry(dpy)
        windows = self._target_windows(dpy)
        _log_capture(
            "private_targets",
            {
                "seq": seq,
                "window_ids": [item.get("window_id") for item in windows],
                "screen_size": [canvas_size[0], canvas_size[1]],
            },
            level=logging.DEBUG,
        )
        for item in windows:
            rect = item["rect"]
            self._redirect_and_damage(dpy, int(item["window_id"]),
                                      int(rect[2]), int(rect[3]))
        self._pump_events(dpy)
        reads: list[tuple[int, tuple[int, bytes | bytearray, int, int]]] = []
        for item in windows:
            wid = int(item["window_id"])
            if not self._paint.painted(wid):
                continue
            try:
                rgb, rw, rh = self._read_window_rgb(dpy, wid)
            except BackendUnavailable:
                continue
            reads.append((wid, (wid, rgb, rw, rh)))
        self._pump_events(dpy)
        layers = self._paint.keep_painted(reads)
        try:
            w, h, rgb, _plan = self._compose_private_canvas(
                canvas_size, windows, layers)
        except NoTargetWindow as exc:
            raise BackendUnavailable(str(exc)) from exc
        now = time.monotonic()
        _log_capture(
            "private_frame",
            {"seq": seq, "width": w, "height": h, "source": self.name},
            level=logging.DEBUG,
        )
        return Frame(
            seq=seq, timestamp=now, width=w, height=h, source=self.name,
            pixels=rgb, encoded=encode_png(w, h, rgb), captured=now,
            owner=self.binding,
        )


def x11_frame_source():
    if not os.environ.get("DISPLAY"):
        raise BackendUnavailable(
            "X11 capture requires DISPLAY to be set (no X11 display found). "
            "Start OpenSkydive inside an X11 session, or use --display-backend synthetic.")
    if os.environ.get("OPENSKYDIVE_X11_CAPTURE") != "tool":
        try:
            return XlibFrameSource()
        except Exception as exc:
            _log_capture(
                "x11_lib_unavailable",
                {"error": _safe_text(exc)},
                level=logging.DEBUG,
            )
            # libX11 unavailable: fall through to screenshot tools
    src = _first_tool([
        ["scrot", "{out}"], ["maim", "{out}"], ["import", "-window", "root", "{out}"],
    ])
    if src is None:
        raise BackendUnavailable(
            "No X11 screenshot tool found (looked for scrot, maim, import). "
            "Install one, use Wayland/grim, or --display-backend synthetic.")
    return src


def wayland_portal_available() -> bool:
    """Probe for the xdg-desktop-portal Screenshot/Screencast service."""
    busctl = shutil.which("busctl")
    if not busctl:
        return False
    try:
        r = subprocess.run(
            [busctl, "--user", "list"],
            capture_output=True, text=True, timeout=5)
        return "org.freedesktop.portal.Desktop" in r.stdout
    except Exception:
        return False


def grim_argv(output: str | None = None) -> list[str]:
    """grim argv template; output=None reads OPENSKYDIVE_WAYLAND_OUTPUT."""
    if output is None:
        output = os.environ.get("OPENSKYDIVE_WAYLAND_OUTPUT", "").strip() or None
    argv = ["grim"]
    if output:
        argv += ["-o", output]
    argv.append("{out}")
    return argv


def wayland_frame_source() -> ToolFrameSource:
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise BackendUnavailable(
            "Wayland capture requires WAYLAND_DISPLAY (not set), or a running "
            "xdg-desktop-portal Screencast session with user consent. "
            "OpenSkydive does not bypass compositor security.")
    src = _first_tool([grim_argv()])
    if src is None:
        raise BackendUnavailable(
            "No Wayland screenshot tool found (looked for grim). On wlroots "
            "compositors install grim; elsewhere use the xdg portal. "
            "OpenSkydive does not bypass compositor security.")
    return src


_NO_GRAPHICAL_SESSION = (
    "no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)")


def _is_private_scope(private_scope: Any) -> bool:
    if private_scope is None or private_scope is False:
        return False
    if isinstance(private_scope, str):
        return bool(private_scope.strip())
    return True


def _extract_private_binding(private_scope: Any):
    if private_scope is None or private_scope is False or private_scope is True:
        return None
    if isinstance(private_scope, str):
        return None
    if isinstance(private_scope, Mapping):
        if isinstance(private_scope.get("binding"), Mapping) or hasattr(
                private_scope.get("binding"), "pid"):
            return binding_from_any(private_scope.get("binding"))
        if isinstance(private_scope.get("target"), Mapping) or hasattr(
                private_scope.get("target"), "pid"):
            return binding_from_any(private_scope.get("target"))
        return binding_from_any(private_scope)
    return binding_from_any(private_scope)


def _selected_capture_source(source, notice: str, *, requested: str,
                             private: bool):
    name = getattr(source, "name", None) or type(source).__name__
    text = _safe_text(notice)
    fallback = "fallback" in text.lower()
    _log_capture(
        "source_fallback" if fallback else "source_selected",
        {
            "requested": requested,
            "private": bool(private),
            "backend": str(name),
            "notice": text,
            "fallback": fallback,
        },
        level=logging.INFO,
    )
    return source, notice


def _refuse_private(reason: str, *, requested: str):
    _log_capture(
        "private_refused",
        {
            "requested": requested,
            "private": True,
            "reason": _safe_text(reason),
        },
        level=logging.INFO,
    )
    raise BackendUnavailable(reason)


def resolve_frame_source(kind: str, private_scope=None, strict: bool = False):
    """Return (source, notice). 'auto' falls back to synthetic with a notice.

    Private mode (``private_scope`` is not None/False) is fail-closed: it
    binds the target and never falls back to synthetic capture, grim, scrot,
    root XGetImage or a full-screen monitor portal.  With ``strict=True`` a
    missing graphical session raises a clear error instead of falling back.
    """
    kind = (kind or "auto").lower()
    private = _is_private_scope(private_scope)
    binding = _extract_private_binding(private_scope) if private else None

    if strict and not private and kind != "synthetic":
        if detect_display_server(os.environ) == "none":
            _log_capture(
                "selection_error",
                {"requested": kind, "private": False,
                 "error": _NO_GRAPHICAL_SESSION},
                level=logging.INFO,
            )
            raise BackendUnavailable(_NO_GRAPHICAL_SESSION)

    if private:
        server = detect_display_server(os.environ)
        if kind == "synthetic":
            _refuse_private(
                "Private mode needs a real display backend; "
                "synthetic capture is not allowed", requested=kind)
        if kind == "x11":
            if server == "none":
                _refuse_private(_NO_GRAPHICAL_SESSION, requested=kind)
            if not os.environ.get("DISPLAY"):
                _refuse_private(
                    "X11 private capture requires DISPLAY to be set.",
                    requested=kind)
            return _selected_capture_source(
                XlibPrivateFrameSource(binding=binding),
                "private x11 composite capture (target-only)",
                requested=kind, private=True)
        if kind == "wayland":
            if server == "none":
                _refuse_private(_NO_GRAPHICAL_SESSION, requested=kind)
            from .portal import PortalFrameSource
            return _selected_capture_source(
                PortalFrameSource(private=True, target=binding),
                "private portal window capture (window only)",
                requested=kind, private=True)
        if kind == "portal":
            if server == "none":
                _refuse_private(_NO_GRAPHICAL_SESSION, requested=kind)
            from .portal import PortalFrameSource
            return _selected_capture_source(
                PortalFrameSource(private=True, target=binding),
                "private portal window capture (window only)",
                requested=kind, private=True)
        if kind == "auto":
            if server == "none":
                _refuse_private(_NO_GRAPHICAL_SESSION, requested=kind)
            if server == "wayland":
                from .portal import PortalFrameSource
                return _selected_capture_source(
                    PortalFrameSource(private=True, target=binding),
                    "private portal window capture (window only)",
                    requested=kind, private=True)
            return _selected_capture_source(
                XlibPrivateFrameSource(binding=binding),
                "private x11 composite capture (target-only)",
                requested=kind, private=True)
        raise BackendUnavailable(f"unknown display backend: {kind!r}")

    if kind == "synthetic":
        return _selected_capture_source(
            SyntheticFrameSource(), "synthetic headless desktop",
            requested=kind, private=False)
    if kind == "x11":
        return _selected_capture_source(
            x11_frame_source(), "x11 tool capture",
            requested=kind, private=False)
    if kind == "wayland":
        return _selected_capture_source(
            wayland_frame_source(), "wayland capture (grim/portal path)",
            requested=kind, private=False)
    if kind == "portal":
        from .portal import PortalFrameSource
        return _selected_capture_source(
            PortalFrameSource(),
            "portal screencast capture (direct impl + gst pipewiresrc)",
            requested=kind, private=False)
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            try:
                return _selected_capture_source(
                    wayland_frame_source(),
                    "wayland capture (grim/portal path)",
                    requested=kind, private=False)
            except BackendUnavailable as grim_exc:
                try:
                    from .portal import PortalFrameSource
                    source = PortalFrameSource()
                    _log_capture(
                        "source_fallback",
                        {
                            "requested": kind,
                            "private": False,
                            "backend": getattr(source, "name", "portal-gst"),
                            "reason": _safe_text(f"grim: {grim_exc}"),
                        },
                        level=logging.INFO,
                    )
                    return _selected_capture_source(
                        source,
                        "portal screencast capture (direct impl + gst pipewiresrc)",
                        requested=kind, private=False)
                except BackendUnavailable as portal_exc:
                    return _selected_capture_source(
                        SyntheticFrameSource(),
                        f"synthetic fallback: grim: {grim_exc}; portal: {portal_exc}",
                        requested=kind, private=False)
        if os.environ.get("DISPLAY"):
            try:
                return _selected_capture_source(
                    x11_frame_source(), "x11 tool capture",
                    requested=kind, private=False)
            except BackendUnavailable as exc:
                return _selected_capture_source(
                    SyntheticFrameSource(), f"synthetic fallback: {exc}",
                    requested=kind, private=False)
        return _selected_capture_source(
            SyntheticFrameSource(), "synthetic headless desktop (no DISPLAY found)",
            requested=kind, private=False)
    _log_capture(
        "selection_error",
        {"requested": kind, "private": False,
         "error": f"unknown display backend: {kind!r}"},
        level=logging.INFO,
    )
    raise BackendUnavailable(f"unknown display backend: {kind!r}")


class FrameProducer(threading.Thread):
    """Streams frames continuously at `fps` into a LatestFrameBuffer."""

    def __init__(self, source, buffer: LatestFrameBuffer, fps: float = 5.0):
        super().__init__(daemon=True, name="openskydive-frame-producer")
        self.source, self.buffer, self.fps = source, buffer, max(0.1, fps)
        # NB: named _stop_event, NOT _stop — threading.Thread defines a
        # _stop() method that join() calls internally; an instance
        # attribute of that name would shadow it (TypeError on join()).
        self._stop_event = threading.Event()
        # Early-capture wake: waking the producer takes the next frame now
        # instead of waiting out the rest of the 1/fps interval (the session
        # requests one after an action so the next plan does not sit idle).
        self._wake = threading.Event()
        self.error: str | None = None

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    def request_frame(self) -> None:
        """Ask the producer to capture the next frame immediately."""
        self._wake.set()

    def run(self) -> None:
        seq, delay = 0, 1.0 / self.fps
        source_name = getattr(self.source, "name", None) or type(self.source).__name__
        last_error: str | None = None
        _log_capture(
            "producer_started",
            {"source": str(source_name), "fps": self.fps},
            level=logging.INFO,
        )
        try:
            while not self._stop_event.is_set():
                self._wake.clear()
                try:
                    self.buffer.put(self.source.grab(seq))
                    seq += 1
                    if last_error is not None:
                        _log_capture(
                            "producer_recovered",
                            {
                                "source": str(source_name),
                                "seq": seq,
                                "previous_error": last_error,
                            },
                            level=logging.INFO,
                        )
                        last_error = None
                except Exception as exc:  # keep the stream alive on transient errors
                    message = str(exc)
                    self.error = message
                    if message != last_error:
                        _log_capture(
                            "grab_error",
                            {
                                "source": str(source_name),
                                "seq": seq,
                                "error": _safe_text(message),
                            },
                            level=logging.WARNING,
                        )
                        last_error = message
                if self._stop_event.is_set():
                    break
                if self._wake.wait(delay):
                    # Cleared at the top of the loop: capture the requested
                    # frame right away, then resume the normal cadence.
                    self._wake.clear()
        finally:
            _log_capture(
                "producer_stopped",
                {
                    "source": str(source_name),
                    "frames": seq,
                    "had_error": last_error is not None or self.error is not None,
                },
                level=logging.INFO,
            )
