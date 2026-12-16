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

import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass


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
        return Frame(seq=seq, timestamp=time.monotonic(), width=w, height=h,
                     source=self.name, pixels=bytes(px))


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
            return Frame(seq=seq, timestamp=time.monotonic(), width=0,
                         height=0, source=self.name, encoded=data)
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
        return Frame(seq=seq, timestamp=time.monotonic(), width=w.value,
                     height=h.value, source=self.name,
                     pixels=rgb, encoded=encode_png(w.value, h.value, rgb))


def x11_frame_source():
    if not os.environ.get("DISPLAY"):
        raise BackendUnavailable(
            "X11 capture requires DISPLAY to be set (no X11 display found). "
            "Start OpenSkydive inside an X11 session, or use --display-backend synthetic.")
    if os.environ.get("OPENSKYDIVE_X11_CAPTURE") != "tool":
        try:
            return XlibFrameSource()
        except Exception:
            pass  # libX11 unavailable: fall through to screenshot tools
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


def resolve_frame_source(kind: str):
    """Return (source, notice). 'auto' falls back to synthetic with a notice."""
    kind = (kind or "auto").lower()
    if kind == "synthetic":
        return SyntheticFrameSource(), "synthetic headless desktop"
    if kind == "x11":
        return x11_frame_source(), "x11 tool capture"
    if kind == "wayland":
        return wayland_frame_source(), "wayland capture (grim/portal path)"
    if kind == "portal":
        from .portal import PortalFrameSource
        return (PortalFrameSource(),
                "portal screencast capture (direct impl + gst pipewiresrc)")
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            try:
                return wayland_frame_source(), "wayland capture (grim/portal path)"
            except BackendUnavailable as grim_exc:
                try:
                    from .portal import PortalFrameSource
                    return (PortalFrameSource(),
                            "portal screencast capture (direct impl + gst pipewiresrc)")
                except BackendUnavailable as portal_exc:
                    return (SyntheticFrameSource(),
                            f"synthetic fallback: grim: {grim_exc}; portal: {portal_exc}")
        if os.environ.get("DISPLAY"):
            try:
                return x11_frame_source(), "x11 tool capture"
            except BackendUnavailable as exc:
                return SyntheticFrameSource(), f"synthetic fallback: {exc}"
        return SyntheticFrameSource(), "synthetic headless desktop (no DISPLAY found)"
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
        while not self._stop_event.is_set():
            self._wake.clear()
            try:
                self.buffer.put(self.source.grab(seq))
                seq += 1
            except Exception as exc:  # keep the stream alive on transient errors
                self.error = str(exc)
            if self._stop_event.is_set():
                break
            if self._wake.wait(delay):
                # Cleared at the top of the loop: capture the requested
                # frame right away, then resume the normal cadence.
                self._wake.clear()
