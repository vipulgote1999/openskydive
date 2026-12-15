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


def x11_frame_source() -> ToolFrameSource:
    if not os.environ.get("DISPLAY"):
        raise BackendUnavailable(
            "X11 capture requires DISPLAY to be set (no X11 display found). "
            "Start OpenSkydive inside an X11 session, or use --display-backend synthetic.")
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


def wayland_frame_source() -> ToolFrameSource:
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise BackendUnavailable(
            "Wayland capture requires WAYLAND_DISPLAY (not set), or a running "
            "xdg-desktop-portal Screencast session with user consent. "
            "OpenSkydive does not bypass compositor security.")
    src = _first_tool([["grim", "{out}"]])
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
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            try:
                return wayland_frame_source(), "wayland capture (grim/portal path)"
            except BackendUnavailable as exc:
                return SyntheticFrameSource(), f"synthetic fallback: {exc}"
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
        self._stop = threading.Event()
        self.error: str | None = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        seq, delay = 0, 1.0 / self.fps
        while not self._stop.is_set():
            try:
                self.buffer.put(self.source.grab(seq))
                seq += 1
            except Exception as exc:  # keep the stream alive on transient errors
                self.error = str(exc)
            self._stop.wait(delay)
