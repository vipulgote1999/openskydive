"""Portal screencast capture backend (direct impl, frontend-bypass).

Creates a ScreenCast session against the wlr impl backend directly
(org.freedesktop.impl.portal.desktop.wlr) via gdbus — the frontend
denies on Android (AccessDenied opening /proc/<pid>/root) — then
captures frames from the started PipeWire stream with gst-launch
pipewiresrc + pngenc to a transient temp PNG (read into memory and
deleted immediately, like ToolFrameSource; never retained).

Requires: gdbus, gst-launch-1.0 with the pipewire plugin
(OPENSKYDIVE_GST_PLUGIN_PATH can point at a source-built plugin dir),
a running notification... er, portal-wlr backend, PipeWire with a
session manager (WirePlumber) so streams link, and the backend's
chooser configured headlessly (see docs/BUILDING-TOOLS.md).
Live-verified under headless sway (1280x720 PNG frames).
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
import time

from .frames import BackendUnavailable, Frame

IMPL_DEST = "org.freedesktop.impl.portal.desktop.wlr"
IMPL_PATH = "/org/freedesktop/portal/desktop"
IMPL_IFACE = "org.freedesktop.impl.portal.ScreenCast"
_SELECT_OPTS = ("@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
                "'cursor-mode': <uint32 2>}")


def extract_stream_node(text: str) -> int | None:
    m = re.search(r"streams': <\[\((?:uint32 )?(\d+),", text or "")
    return int(m.group(1)) if m else None


def gst_capture_argv(node_id: int, out_path: str, timeout: int = 5) -> list[str]:
    return ["timeout", "-s", "INT", str(timeout), "gst-launch-1.0", "-q",
            "pipewiresrc", f"path={node_id}", "!", "videoconvert", "!",
            "pngenc", "!", "filesink", f"location={out_path}"]


def _response_code(text: str) -> int | None:
    m = re.search(r"uint32 (\d+)", text or "")
    return int(m.group(1)) if m else None


class PortalFrameSource:
    """FrameSource backed by a direct-impl portal screencast session."""

    name = "portal-gst"

    def __init__(self, capture_timeout: int = 5):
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

    def grab(self, seq: int) -> Frame:
        node_id = self._ensure_session()
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        os.unlink(path)  # gst filesink creates it; transient, never retained
        env = dict(os.environ)
        plugin_path = os.environ.get("OPENSKYDIVE_GST_PLUGIN_PATH")
        if plugin_path:
            env["GST_PLUGIN_PATH"] = (
                plugin_path + os.pathsep + env.get("GST_PLUGIN_PATH", ""))
        argv = gst_capture_argv(node_id, path, self._capture_timeout)
        try:
            try:
                r = subprocess.run(argv, capture_output=True, text=True, env=env,
                                   timeout=self._capture_timeout + 10,
                                   stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                raise BackendUnavailable("portal gst capture timed out")
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError as exc:
                raise BackendUnavailable(f"portal capture produced no frame: {exc}") from exc
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        if len(data) < 100 or data[:8] != b"\x89PNG\r\n\x1a\n":
            err = (r.stderr or "").strip()[:200]
            raise BackendUnavailable(
                f"portal capture produced invalid PNG ({len(data)} bytes): "
                f"rc={r.returncode} err={err}")
        width, height = struct.unpack(">II", data[16:24])
        return Frame(seq=seq, timestamp=time.monotonic(), width=width,
                     height=height, source=self.name, encoded=data)
