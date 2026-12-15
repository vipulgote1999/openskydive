"""Portal screencast capture backend (direct impl, frontend-bypass).

Creates a ScreenCast session against the wlr impl backend directly
(org.freedesktop.impl.portal.desktop.wlr) via gdbus — the frontend
denies on Android (AccessDenied opening /proc/<pid>/root) — then
streams frames continuously from the started PipeWire stream through
a persistent gst-launch pipeline (pipewiresrc -> videoconvert ->
pngenc -> fdsink); each grab() returns the next PNG frame parsed
from the stream (feed-style LENGTH/IEND chunk walking).
Requires: gdbus, gst-launch-1.0 with the pipewire plugin
(OPENSKYDIVE_GST_PLUGIN_PATH can point at a source-built plugin dir),
a running portal-wlr backend with headless chooser config, PipeWire
with a session manager (WirePlumber) so streams link.
Live-verified under headless sway (1280x720 PNG frames, 2 grabs).
"""
from __future__ import annotations

import os
import re
import select
import shutil
import struct
import subprocess
import time

from .frames import BackendUnavailable, Frame

IMPL_DEST = "org.freedesktop.impl.portal.desktop.wlr"
IMPL_PATH = "/org/freedesktop/portal/desktop"
IMPL_IFACE = "org.freedesktop.impl.portal.ScreenCast"
_SELECT_OPTS = ("@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
                "'cursor-mode': <uint32 2>}")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def extract_stream_node(text: str) -> int | None:
    m = re.search(r"streams': <\[\((?:uint32 )?(\d+),", text or "")
    return int(m.group(1)) if m else None


def _response_code(text: str) -> int | None:
    m = re.search(r"uint32 (\d+)", text or "")
    return int(m.group(1)) if m else None


def gst_capture_argv(node_id: int, out_path: str, timeout: int = 5) -> list[str]:
    """One-shot capture argv (kept for compatibility/debugging)."""
    return ["timeout", "-s", "INT", str(timeout), "gst-launch-1.0", "-q",
            "pipewiresrc", f"path={node_id}", "!", "videoconvert", "!",
            "pngenc", "!", "filesink", f"location={out_path}"]


def _extract_png_frames(buf: bytearray) -> list[bytes]:
    """Pop every complete PNG frame from the head of `buf` (streaming
    pngenc output), leaving any partial trailing frame in place."""
    frames: list[bytes] = []
    while True:
        if len(buf) < 8:
            break
        if bytes(buf[:8]) != _PNG_SIG:
            raise ValueError("stream is not PNG")
        pos = 8
        complete_end = None
        while pos + 8 <= len(buf):
            ln = struct.unpack(">I", bytes(buf[pos:pos + 4]))[0]
            typ = bytes(buf[pos + 4:pos + 8])
            chunk_end = pos + 8 + ln + 4
            if chunk_end > len(buf):
                break
            if typ == b"IEND":
                complete_end = chunk_end
                break
            pos = chunk_end
        if complete_end is None:
            break
        frames.append(bytes(buf[:complete_end]))
        del buf[:complete_end]
    return frames


class PortalFrameSource:
    """Streaming FrameSource backed by a direct-impl portal session."""

    name = "portal-gst"

    def __init__(self, capture_timeout: int = 15):
        if not os.environ.get("WAYLAND_DISPLAY"):
            raise BackendUnavailable(
                "portal capture requires WAYLAND_DISPLAY (not set).")
        if not shutil.which("gdbus"):
            raise BackendUnavailable(
                "gdbus not found (needed for portal impl calls).")
        if not shutil.which("gst-launch-1.0"):
            raise BackendUnavailable(
                "gst-launch-1.0 not found (needed for pipewiresrc capture).")
        self._capture_timeout = capture_timeout
        self._node_id: int | None = None
        self._proc: subprocess.Popen | None = None
        self._buf = bytearray()
        self._frames: list[bytes] = []

    def _call(self, method: str, *args: str, timeout: int = 25) -> tuple[str, int]:
        cmd = ["gdbus", "call", "--session", "--dest", IMPL_DEST,
               "--object-path", IMPL_PATH, "--method", f"{IMPL_IFACE}.{method}",
               *args]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return "", 124
        return (r.stdout or "") + (r.stderr or ""), r.returncode

    def _ensure_session(self) -> int:
        if self._node_id is not None:
            return self._node_id
        stamp = str(os.getpid())
        request_handle = f"/org/freedesktop/portal/desktop/request/openskydive_probe{stamp}"
        session_handle = f"/org/freedesktop/portal/desktop/request/openskydive_session{stamp}"
        out, rc = self._call("CreateSession", request_handle, session_handle,
                             "openskydive", "@a{sv} {}")
        if rc != 0 or _response_code(out) != 0:
            raise BackendUnavailable(f"portal CreateSession failed: {out[:200]}")
        out, rc = self._call("SelectSources", request_handle, session_handle,
                             "openskydive", _SELECT_OPTS)
        if rc != 0 or _response_code(out) != 0:
            raise BackendUnavailable(f"portal SelectSources failed: {out[:200]}")
        start_request = f"/org/freedesktop/portal/desktop/request/openskydive_start{stamp}"
        out, rc = self._call("Start", start_request, session_handle,
                             "openskydive", "", "@a{sv} {}")
        if rc != 0 or _response_code(out) != 0:
            raise BackendUnavailable(f"portal Start failed: {out[:200]}")
        node = extract_stream_node(out)
        if node is None:
            raise BackendUnavailable(
                f"portal Start returned no stream node: {out[:200]}")
        self._node_id = node
        return node

    def _start_pipeline(self, node_id: int) -> None:
        env = dict(os.environ)
        plugin_path = os.environ.get("OPENSKYDIVE_GST_PLUGIN_PATH")
        if plugin_path:
            env["GST_PLUGIN_PATH"] = (
                plugin_path + os.pathsep + env.get("GST_PLUGIN_PATH", ""))
        argv = ["gst-launch-1.0", "-q", "pipewiresrc", f"path={node_id}",
                "!", "videoconvert", "!", "pngenc", "!", "fdsink", "fd=1"]
        self._proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, env=env)

    def _read_frame(self, timeout: float) -> bytes:
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            if self._frames:
                return self._frames.pop(0)
            if self._proc.poll() is not None:
                raise BackendUnavailable(
                    f"portal gst pipeline exited rc={self._proc.returncode}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BackendUnavailable(
                    f"portal stream produced no frame within {timeout}s")
            ready, _, _ = select.select([fd], [], [], min(0.5, remaining))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise BackendUnavailable("portal gst pipeline EOF")
            self._buf += chunk
            try:
                self._frames.extend(_extract_png_frames(self._buf))
            except ValueError as exc:
                raise BackendUnavailable(f"portal stream corrupt: {exc}") from exc

    def grab(self, seq: int) -> Frame:
        node_id = self._ensure_session()
        if self._proc is None:
            self._start_pipeline(node_id)
        try:
            data = self._read_frame(self._capture_timeout)
        except BackendUnavailable:
            self.close()  # restart pipeline on next grab
            raise
        width, height = struct.unpack(">II", data[16:24])
        return Frame(seq=seq, timestamp=time.monotonic(), width=width,
                     height=height, source=self.name, encoded=data)

    def close(self) -> None:
        if self._proc is not None:
            proc, self._proc = self._proc, None
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
        self._buf.clear()
        self._frames.clear()
