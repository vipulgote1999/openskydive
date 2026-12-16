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

import glob
import logging
import os
import re
import select
import shutil
import struct
import subprocess
import time
from typing import NamedTuple

from . import logging_utils as _logging_utils
from .frames import BackendUnavailable, Frame
from .privacy import TargetBinding, binding_from_any

_LOG_TEXT_LIMIT = 300


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_text(value, limit: int = _LOG_TEXT_LIMIT) -> str:
    try:
        return _logging_utils.redact(str(value))[:limit]
    except Exception:
        return "<unprintable>"


def _log_portal(event: str, data: dict | None = None, *,
                level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "capture", event, data or {}, level=level, component="portal")
    except Exception:
        pass

IMPL_DEST = "org.freedesktop.impl.portal.desktop.wlr"
IMPL_PATH = "/org/freedesktop/portal/desktop"
IMPL_IFACE = "org.freedesktop.impl.portal.ScreenCast"
SOURCE_MONITOR = 1
SOURCE_WINDOW = 2
_SELECT_OPTS = ("@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
                "'cursor-mode': <uint32 2>}")
_SELECT_OPTS_PRIVATE = ("@a{sv} {'types': <uint32 2>, 'multiple': <false>, "
                        "'cursor-mode': <uint32 2>}")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_GST_PLUGIN_HINT = (
    "install the GStreamer PipeWire plugin (libgstpipewire) or set "
    "OPENSKYDIVE_GST_PLUGIN_PATH to the plugin directory")


def select_sources_opts(private: bool = False) -> str:
    """GVariant SelectSources options: window-only (2) vs monitor+window (3)."""
    return _SELECT_OPTS_PRIVATE if private else _SELECT_OPTS


class StreamInfo(NamedTuple):
    node_id: int | None
    source_type: int | None

    @property
    def node(self) -> int | None:
        return self.node_id


def extract_stream_info(response: str) -> StreamInfo:
    """Parse the first portal Start stream: (node id, source_type)."""
    text = response if isinstance(response, str) else ""
    m = re.search(r"streams': <\[\((?:uint32 )?(\d+),", text)
    if not m:
        return StreamInfo(None, None)
    node_id = int(m.group(1))
    tail = text[m.end():m.end() + 4096]
    source_match = re.search(
        r"'source_type'\s*:\s*<uint32\s+(\d+)>", tail)
    source_type = int(source_match.group(1)) if source_match else None
    return StreamInfo(node_id, source_type)


def extract_stream_node(text: str) -> int | None:
    return extract_stream_info(text).node_id


def extract_session_handle(text: str) -> str | None:
    """Parse a ``session_handle`` object path from a portal response, if any."""
    raw = text if isinstance(text, str) else ""
    patterns = (
        r"'session_handle'\s*:\s*<\s*(?:objectpath\s+)?['\"]?"
        r"(/[^'\"<>\s]+)['\"]?\s*>",
        r"['\"]?session_handle['\"]?\s*[:=]\s*['\"]?"
        r"(/[A-Za-z0-9_./-]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, raw)
        if match:
            return match.group(1)
    return None


def _results_map_without_session_handle(text: str) -> bool:
    """True when a successful CreateSession response has non-empty results
    but no session_handle key (direct impl returns an empty map and we keep
    the handle path we passed to it)."""
    raw = (text or "").strip()
    if not raw:
        return False
    if "session_handle" in raw:
        return False
    if re.fullmatch(
            r"\(uint32\s+\d+\s*,\s*@?a\{sv\}\s*\{\s*\}\s*,?\s*\)",
            raw):
        return False
    # Anything after the response code that looks like a non-empty dict.
    m = re.match(r"^\(uint32\s+\d+\s*,\s*(.*)\)$", raw, re.S)
    if not m:
        return False
    rest = m.group(1).strip()
    if rest in ("@a{sv} {}", "@a{sv}{}", "{}"):
        return False
    return "{" in rest and not rest.startswith("@a{sv} {}")


def _gst_plugin_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    plugin_path = os.environ.get("OPENSKYDIVE_GST_PLUGIN_PATH")
    if plugin_path:
        env["GST_PLUGIN_PATH"] = (
            plugin_path + os.pathsep + env.get("GST_PLUGIN_PATH", ""))
    return env


def _pipewire_plugin_available() -> tuple[bool, str]:
    """Feature-gate the gst-launch pipewiresrc plugin with a clear hint."""
    env = _gst_plugin_env()
    inspect = shutil.which("gst-inspect-1.0")
    if inspect:
        try:
            proc = subprocess.run(
                [inspect, "pipewiresrc"], capture_output=True, text=True,
                timeout=5, stdin=subprocess.DEVNULL, env=env)
        except FileNotFoundError:
            proc = None
        except Exception as exc:
            # A fake/partial PATH can make the probe fail; fall back to a
            # filesystem check rather than falsely rejecting real plugins.
            proc = None
            _ = exc
        if proc is not None:
            if proc.returncode == 0:
                return True, ""
            message = (
                f"GStreamer pipewiresrc plugin is missing; {_GST_PLUGIN_HINT}")
            _log_portal(
                "feature_gate_failed",
                {"feature": "pipewiresrc", "tool": "gst-inspect-1.0",
                 "reason": message},
                level=logging.INFO,
            )
            return False, message
    plugin_path = os.environ.get("OPENSKYDIVE_GST_PLUGIN_PATH")
    search_dirs: list[str] = []
    if plugin_path:
        search_dirs.extend(part for part in plugin_path.split(os.pathsep) if part)
    gst_path = env.get("GST_PLUGIN_PATH", "")
    search_dirs.extend(part for part in gst_path.split(os.pathsep) if part)
    if not plugin_path:
        search_dirs.extend(glob.glob("/usr/lib/*/gstreamer-1.0"))
        search_dirs.extend(glob.glob("/usr/lib64/gstreamer-1.0"))
    for directory in search_dirs:
        try:
            if glob.glob(os.path.join(directory, "libgstpipewire*")):
                return True, ""
        except OSError:
            continue
    message = f"GStreamer pipewiresrc plugin is missing; {_GST_PLUGIN_HINT}"
    _log_portal(
        "feature_gate_failed",
        {"feature": "pipewiresrc", "reason": message},
        level=logging.INFO,
    )
    return False, message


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

    def __init__(self, capture_timeout: int = 30, private: bool = False,
                 target=None, binding=None):
        if not os.environ.get("WAYLAND_DISPLAY"):
            reason = "portal capture requires WAYLAND_DISPLAY (not set)."
            _log_portal("backend_unavailable", {"reason": reason},
                        level=logging.INFO)
            raise BackendUnavailable(reason)
        if not shutil.which("gdbus"):
            reason = "gdbus not found (needed for portal impl calls)."
            _log_portal("backend_unavailable", {"reason": reason, "tool": "gdbus"},
                        level=logging.INFO)
            raise BackendUnavailable(reason)
        if not shutil.which("gst-launch-1.0"):
            reason = "gst-launch-1.0 not found (needed for pipewiresrc capture)."
            _log_portal("backend_unavailable",
                        {"reason": reason, "tool": "gst-launch-1.0"},
                        level=logging.INFO)
            raise BackendUnavailable(reason)
        plugin_ok, plugin_error = _pipewire_plugin_available()
        if not plugin_ok:
            _log_portal(
                "backend_unavailable",
                {"reason": plugin_error, "feature": "pipewiresrc"},
                level=logging.INFO,
            )
            raise BackendUnavailable(plugin_error)
        raw_binding = binding if binding is not None else target
        self.binding = (binding_from_any(raw_binding)
                        if raw_binding is not None else None)
        self.private = bool(private) or self.binding is not None
        self._select_opts = select_sources_opts(self.private)
        self._capture_timeout = capture_timeout
        self._node_id: int | None = None
        self.source_type: int | None = None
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
            _log_portal(
                "call_timeout",
                {"method": method, "timeout_s": timeout},
                level=logging.WARNING,
            )
            return "", 124
        if r.returncode != 0:
            _log_portal(
                "call_failed",
                {
                    "method": method,
                    "returncode": r.returncode,
                    "stderr": _safe_text(r.stderr or ""),
                },
                level=logging.WARNING,
            )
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
            reason = f"portal CreateSession failed: {out[:200]}"
            _log_portal(
                "session_error",
                {"stage": "create_session", "returncode": rc,
                 "error": _safe_text(reason)},
                level=logging.WARNING,
            )
            raise BackendUnavailable(reason)
        reported_handle = extract_session_handle(out)
        if reported_handle:
            session_handle = reported_handle
        elif _results_map_without_session_handle(out):
            _log_portal("session_error", {"stage": "create_session",
                                          "error": "no session handle"},
                        level=logging.WARNING)
            raise BackendUnavailable("no session handle")
        elif "'session_handle'" in out:
            _log_portal("session_error", {"stage": "create_session",
                                          "error": "no session handle"},
                        level=logging.WARNING)
            raise BackendUnavailable("no session handle")
        if not session_handle:
            _log_portal("session_error", {"stage": "create_session",
                                          "error": "no session handle"},
                        level=logging.WARNING)
            raise BackendUnavailable("no session handle")
        _log_portal(
            "session_opened",
            {"session_handle": session_handle, "request_handle": request_handle},
            level=logging.INFO,
        )
        out, rc = self._call("SelectSources", request_handle, session_handle,
                             "openskydive", self._select_opts)
        if rc != 0 or _response_code(out) != 0:
            reason = f"portal SelectSources failed: {out[:200]}"
            _log_portal(
                "session_error",
                {"stage": "select_sources", "returncode": rc,
                 "session_handle": session_handle, "error": _safe_text(reason)},
                level=logging.WARNING,
            )
            raise BackendUnavailable(reason)
        _log_portal(
            "select_sources",
            {
                "session_handle": session_handle,
                "private": bool(self.private),
                "options": self._select_opts,
            },
            level=logging.INFO,
        )
        start_request = f"/org/freedesktop/portal/desktop/request/openskydive_start{stamp}"
        out, rc = self._call("Start", start_request, session_handle,
                             "openskydive", "", "@a{sv} {}")
        if rc != 0 or _response_code(out) != 0:
            reason = f"portal Start failed: {out[:200]}"
            _log_portal(
                "session_error",
                {"stage": "start", "returncode": rc,
                 "session_handle": session_handle, "error": _safe_text(reason)},
                level=logging.WARNING,
            )
            raise BackendUnavailable(reason)
        info = extract_stream_info(out)
        if info.node_id is None:
            _log_portal(
                "session_error",
                {"stage": "start", "session_handle": session_handle,
                 "error": "the portal started no stream"},
                level=logging.WARNING,
            )
            raise BackendUnavailable("the portal started no stream")
        if self.private and info.source_type != SOURCE_WINDOW:
            _log_portal(
                "private_source_violation",
                {
                    "node_id": info.node_id,
                    "source_type": info.source_type,
                    "expected_source_type": SOURCE_WINDOW,
                    "private": True,
                    "session_handle": session_handle,
                },
                level=logging.WARNING,
            )
            raise BackendUnavailable(
                "Private mode needs a window, and a whole screen was picked")
        self._node_id = info.node_id
        self.source_type = info.source_type
        _log_portal(
            "start",
            {
                "session_handle": session_handle,
                "node_id": info.node_id,
                "source_type": info.source_type,
                "private": bool(self.private),
            },
            level=logging.INFO,
        )
        return info.node_id

    def _start_pipeline(self, node_id: int) -> None:
        env = _gst_plugin_env()
        argv = ["gst-launch-1.0", "-q", "pipewiresrc", f"path={node_id}",
                "!", "videoconvert", "!", "pngenc", "!", "fdsink", "fd=1"]
        _log_portal(
            "pipewire_start",
            {
                "node_id": node_id,
                "private": bool(getattr(self, "private", False)),
                "source_type": getattr(self, "source_type", None),
                "argv": argv,
            },
            level=logging.INFO,
        )
        try:
            self._proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, env=env)
        except Exception as exc:
            _log_portal(
                "pipeline_error",
                {"node_id": node_id, "error": _safe_text(exc)},
                level=logging.WARNING,
            )
            raise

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
        except BackendUnavailable as exc:
            _log_portal(
                "grab_error",
                {
                    "seq": seq,
                    "node_id": node_id,
                    "error": _safe_text(exc),
                    "action": "reset_pipeline",
                },
                level=logging.WARNING,
            )
            self.close()  # restart pipeline on next grab
            raise
        width, height = struct.unpack(">II", data[16:24])
        now = time.monotonic()
        _log_portal(
            "frame",
            {
                "seq": seq,
                "node_id": node_id,
                "width": width,
                "height": height,
                "source": self.name,
            },
            level=logging.DEBUG,
        )
        return Frame(seq=seq, timestamp=now, width=width, height=height,
                     source=self.name, encoded=data, captured=now,
                     owner=self.binding if self.private else None)

    def close(self) -> None:
        had_proc = self._proc is not None
        terminated = False
        if self._proc is not None:
            proc, self._proc = self._proc, None
            try:
                proc.terminate()
                proc.wait(timeout=5)
                terminated = True
            except Exception as exc:
                _log_portal(
                    "pipeline_stop_error",
                    {"error": _safe_text(exc)},
                    level=logging.WARNING,
                )
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
        buffered_bytes = len(self._buf)
        buffered_frames = len(self._frames)
        self._buf.clear()
        self._frames.clear()
        _log_portal(
            "close",
            {
                "had_pipeline": had_proc,
                "terminated": terminated,
                "discarded_frames": buffered_frames,
                "discarded_bytes": buffered_bytes,
                "node_id": getattr(self, "_node_id", None),
            },
            level=logging.INFO,
        )
