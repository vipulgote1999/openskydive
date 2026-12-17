"""On-demand lifecycle for the local Dexter model server.

The application owns the model server lifetime:

- When an app starts with a Dexter-using backend (`--backend planned`,
  `hybrid`, `dexter`) the server is auto-started (systemd user unit
  ``dexter-server.service``, or the command configured in
  ``OPENSKYDIVE_DEXTER_SERVICE``).
- While the app is active, each instruction/plan step calls
  ``touch_activity()``. If the app is idle for
  ``OPENSKYDIVE_IDLE_UNLOAD_S`` seconds (default **60**), the manager
  stops the service — freeing the model's VRAM/RAM. ``0`` disables
  idle offload.
- A later instruction triggers ``ensure_loaded()`` before the Dexter
  call, restarting the service (weights stay in the HF cache; the
  server only listens once loaded, so readiness is a TCP connect).
- On app exit (``atexit``) the service is stopped (model unloaded).

The server has no in-process unload API, so unloading is process
stop/start through systemd. If no such user unit exists (or systemd
is unavailable), the manager is a no-op and an externally-managed
server keeps working exactly as before.
"""
from __future__ import annotations

import atexit
import logging
import os
import socket
import subprocess
import threading
import time

from . import logging_utils as _logging_utils
from .netpolicy import URLPolicyError, validate_local_provider_url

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


def _log_lifecycle(event: str, data: dict | None = None, *,
                   level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "lifecycle", event, data or {}, level=level,
            component="model_lifecycle")
    except Exception:
        pass

DEFAULT_IDLE_UNLOAD_S = 60.0
DEFAULT_SERVICE = "dexter-server.service"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def system_available_mb():
    """Available system RAM in MB (Linux /proc/meminfo MemAvailable)."""
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return None


def gpu_available_mb():
    """Minimum free GPU memory across NVIDIA GPUs in MB, or None."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            vals = [float(x.strip()) for x in r.stdout.splitlines()
                    if x.strip()]
            if vals:
                return min(vals)
    except Exception:
        pass
    return None


def port_ready(url: str, timeout: float = 0.5) -> bool:
    """True when the server's websocket port accepts TCP connections
    (the upstream Dexter server only binds after loading weights).

    Only loopback ``ws://`` URLs without userinfo are probed; non-loopback,
    ``wss://``, malformed or credential-bearing URLs return False without
    opening a socket."""
    try:
        parsed = validate_local_provider_url(url, allowed_schemes=("ws",))
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else 80
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (URLPolicyError, OSError, ValueError):
        return False
    except Exception:
        return False


class ServerIdleManager:
    """Start-on-app-start, idle-unload, reload-on-demand supervisor."""

    def __init__(self, *, service: str | None = None,
                 idle_s: float | None = None, poll_s: float = 2.0,
                 runner=None, is_active=None, available=None,
                 ready=None, clock=None, log=None,
                 min_memory_mb: float | None = None,
                 min_gpu_mb: float | None = None,
                 min_load_gpu_mb: float | None = None,
                 memory_free_mb=None, gpu_free_mb=None):
        self.service = (service
                        or os.environ.get("OPENSKYDIVE_DEXTER_SERVICE")
                        or DEFAULT_SERVICE)
        self.idle_s = (_env_float("OPENSKYDIVE_IDLE_UNLOAD_S",
                                  DEFAULT_IDLE_UNLOAD_S)
                       if idle_s is None else float(idle_s))
        self.poll_s = float(poll_s)
        self._runner = runner or self._systemctl
        self._active = is_active or self._service_active
        self._available_fn = available or self._unit_exists
        self._ready = ready
        self._clock = clock or time.monotonic
        self._log = log or (lambda m: print(
            f"[model-lifecycle] {m}", flush=True))
        # Safety: unload the model when the system runs low on memory
        # (RAM or GPU VRAM), independent of the idle timer. Defaults
        # 1024 MB system RAM free / 512 MB GPU VRAM free; 0 disables
        # each check. Override with OPENSKYDIVE_LOW_MEMORY_MB /
        # OPENSKYDIVE_LOW_GPU_MB.
        if min_memory_mb is None:
            min_memory_mb = _env_float("OPENSKYDIVE_LOW_MEMORY_MB", 1024.0)
        if min_gpu_mb is None:
            min_gpu_mb = _env_float("OPENSKYDIVE_LOW_GPU_MB", 512.0)
        self.min_memory_mb = float(min_memory_mb)
        self.min_gpu_mb = float(min_gpu_mb)
        if min_load_gpu_mb is None:
            # Before starting the model: require this much free VRAM
            # (measured model footprint ~2.3-4 GB on the 6 GB host).
            # Avoids CUDA OOM thrash when another app holds the GPU.
            min_load_gpu_mb = _env_float(
                "OPENSKYDIVE_DEXTER_MIN_FREE_MB", 3000.0)
        self.min_load_gpu_mb = float(min_load_gpu_mb)
        self._mem_free = memory_free_mb or system_available_mb
        self._gpu_free = gpu_free_mb or gpu_available_mb
        self.last_activity: float | None = None
        # True only when this process started the systemd service. Used by
        # the app-exit hook so a short-lived CLI/probe process does not stop a
        # model server that another OpenSkydive process already loaded.
        self._started_by_us = False
        # Human-readable model lifecycle state shown in the UI footer
        self.status_text: str | None = None
        self.status_kind: str = ""  # loading|loaded|idle-unloaded|memory-unloaded|blocked
        self._busy = 0  # active instruction count (never idle-unload while busy)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_evt: threading.Event | None = None
        self._shutdown_done = False

    # -- systemd helpers -------------------------------------------------
    def _systemctl(self, action: str) -> bool:
        try:
            r = subprocess.run(
                ["systemctl", "--user", action, self.service],
                capture_output=True, timeout=120)
            return r.returncode == 0
        except Exception:
            return False

    def _unit_exists(self) -> bool:
        try:
            r = subprocess.run(
                ["systemctl", "--user", "cat", self.service],
                capture_output=True, timeout=10)
            return r.returncode == 0
        except Exception:
            return False

    def _service_active(self) -> bool:
        try:
            r = subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet",
                 self.service], capture_output=True, timeout=10)
            return r.returncode == 0
        except Exception:
            return False

    def available(self) -> bool:
        try:
            return bool(self._available_fn())
        except Exception:
            return False

    def active(self) -> bool:
        try:
            return bool(self._active())
        except Exception:
            return False

    def _is_ready(self) -> bool:
        if not self.active():
            return False
        if self._ready is not None:
            try:
                return bool(self._ready())
            except Exception:
                return False
        return True

    # -- public lifecycle ------------------------------------------------
    def _set_status(self, text: str, kind: str) -> None:
        old_text, old_kind = self.status_text, self.status_kind
        self.status_text = text
        self.status_kind = kind
        if (old_text, old_kind) != (text, kind):
            _log_lifecycle(
                "status",
                {
                    "service": self.service,
                    "kind": kind,
                    "previous_kind": old_kind or None,
                    "text": _safe_text(text),
                },
                level=logging.INFO,
            )

    def touch(self) -> None:
        with self._lock:
            self.last_activity = self._clock()

    def begin(self) -> None:
        with self._lock:
            self._busy += 1
            self.last_activity = self._clock()

    def end(self) -> None:
        with self._lock:
            self._busy = max(0, self._busy - 1)
            self.last_activity = self._clock()

    def ensure_loaded(self, timeout_s: float = 120.0,
                      ready=None) -> bool:
        """Make sure the model server is up before a plan call.
        Starts the service if needed and waits until ready (TCP port
        open or supplied ``ready`` callback). Returns True when ready."""
        if not self.available():
            _log_lifecycle(
                "ensure_loaded_skipped",
                {"service": self.service, "reason": "manager unavailable"},
                level=logging.DEBUG,
            )
            return False
        with self._lock:
            self.last_activity = self._clock()
            if self.active():
                self._set_status("model loaded", "loaded")
                _log_lifecycle(
                    "already_loaded",
                    {"service": self.service},
                    level=logging.DEBUG,
                )
                return True
        # An externally-started server already listening is fine even
        # if systemd reports inactive — do not try to start another.
        if ready is not None:
            try:
                if ready():
                    self._set_status("model loaded", "loaded")
                    self.touch()
                    _log_lifecycle(
                        "already_loaded",
                        {"service": self.service, "source": "ready_probe"},
                        level=logging.DEBUG,
                    )
                    return True
            except Exception:
                pass
        if self.min_load_gpu_mb > 0:
            try:
                gfree = self._gpu_free()
            except Exception:
                gfree = None
            if gfree is not None and gfree < self.min_load_gpu_mb:
                reason = (
                    f"insufficient free GPU memory for model "
                    f"({gfree:.0f} MB free < {self.min_load_gpu_mb:g} MB "
                    f"required) — not loading")
                _log_lifecycle(
                    "load_blocked",
                    {
                        "service": self.service,
                        "reason": reason,
                        "gpu_free_mb": round(float(gfree), 1),
                        "min_load_gpu_mb": self.min_load_gpu_mb,
                    },
                    level=logging.WARNING,
                )
                self._log(reason)
                self._set_status(
                    f"model not loaded — low GPU memory "
                    f"({gfree:.0f} MB free)", "blocked")
                return False
        _log_lifecycle(
            "start",
            {"service": self.service, "reason": "ensure_loaded"},
            level=logging.INFO,
        )
        self._log(f"starting {self.service} (loading model)")
        self._set_status("model loading…", "loading")
        if not self._runner("start"):
            _log_lifecycle(
                "start_failed",
                {"service": self.service, "error": "service start failed"},
                level=logging.WARNING,
            )
            self._log("failed to start service")
            self._set_status("model not loaded — service start failed",
                             "blocked")
            return False
        self._started_by_us = True
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        check = ready or self._ready
        started_wall = time.monotonic()
        inactive_since = None
        while time.monotonic() < deadline:
            if self.active():
                inactive_since = None
                # systemd is-active is true right after process start
                # (Type=simple); a supplied readiness probe waits for
                # the websocket port / handshake.
                if check is None:
                    _log_lifecycle(
                        "loaded",
                        {"service": self.service},
                        level=logging.INFO,
                    )
                    self._log("model loaded")
                    self._set_status("model loaded", "loaded")
                    return True
                try:
                    if check():
                        _log_lifecycle(
                            "loaded",
                            {"service": self.service},
                            level=logging.INFO,
                        )
                        self._log("model loaded")
                        self._set_status("model loaded", "loaded")
                        return True
                except Exception:
                    pass
            else:
                # The service can start and immediately die (another app's
                # lifecycle monitor, crash, OOM). Do not sit on a 120s timeout
                # when systemd already reports it is not running.
                now = time.monotonic()
                if inactive_since is None:
                    inactive_since = now
                elif (now - inactive_since > 2.0
                      and now - started_wall > 1.0):
                    _log_lifecycle(
                        "load_failed",
                        {"service": self.service,
                         "reason": "service exited during load"},
                        level=logging.WARNING,
                    )
                    self._log("model load failed (service exited)")
                    self._set_status(
                        "model not loaded — service exited", "blocked")
                    return False
            time.sleep(0.25)
        _log_lifecycle(
            "load_timeout",
            {"service": self.service, "timeout_s": float(timeout_s)},
            level=logging.WARNING,
        )
        self._log("timed out waiting for model to load")
        self._set_status("model not loaded — load timed out", "blocked")
        return False

    def check_idle(self) -> bool:
        """One idle check: stop the service when the app has been idle
        past ``idle_s``. Returns True when the service was stopped."""
        if self.idle_s <= 0:
            return False
        with self._lock:
            if self._busy > 0:
                return False  # active instruction; never unload mid-task
            last = self.last_activity
            if last is None:
                return False
            if self._clock() - last < self.idle_s:
                return False
            if not self.available() or not self.active():
                return False
            # Never idle-stop a service another OpenSkydive process loaded:
            # an idle manager in one process would otherwise bounce/kill the
            # model server another process (or CLI trial) just started.
            if not self._started_by_us:
                return False
            _log_lifecycle(
                "idle_unload",
                {"service": self.service, "idle_s": self.idle_s},
                level=logging.INFO,
            )
            self._log(f"app idle for {self.idle_s:g}s — "
                      f"unloading model (stopping {self.service})")
            ok = self._runner("stop")
            if ok:
                self._started_by_us = False
                _log_lifecycle(
                    "unloaded",
                    {"service": self.service, "reason": "idle",
                     "idle_s": self.idle_s},
                    level=logging.INFO,
                )
                self._log("model unloaded (memory freed)")
                self._set_status(
                    f"model unloaded — idle {self.idle_s:g}s",
                    "idle-unloaded")
            else:
                _log_lifecycle(
                    "stop_failed",
                    {"service": self.service, "reason": "idle"},
                    level=logging.WARNING,
                )
            return bool(ok)

    def check_memory_pressure(self) -> bool:
        """Unload the model when free memory is critically low.
        Returns True when the service was stopped."""
        if self.min_memory_mb <= 0 and self.min_gpu_mb <= 0:
            return False
        if not self.available() or not self.active():
            return False
        reason = None
        if self.min_memory_mb > 0:
            try:
                free = self._mem_free()
            except Exception:
                free = None
            if free is not None and free < self.min_memory_mb:
                reason = (f"system memory low ({free:.0f} MB free < "
                          f"{self.min_memory_mb:g} MB)")
        if reason is None and self.min_gpu_mb > 0:
            try:
                gfree = self._gpu_free()
            except Exception:
                gfree = None
            if gfree is not None and gfree < self.min_gpu_mb:
                reason = (f"GPU memory low ({gfree:.0f} MB free < "
                          f"{self.min_gpu_mb:g} MB)")
        if reason is None:
            return False
        _log_lifecycle(
            "memory_unload",
            {"service": self.service, "reason": reason},
            level=logging.INFO,
        )
        self._log(f"memory pressure: {reason} — unloading model")
        ok = self._runner("stop")
        if ok:
            _log_lifecycle(
                "unloaded",
                {"service": self.service, "reason": "memory_pressure",
                 "detail": reason},
                level=logging.INFO,
            )
            self._log("model unloaded (memory freed)")
            self._set_status(f"model unloaded — {reason}",
                             "memory-unloaded")
        else:
            _log_lifecycle(
                "stop_failed",
                {"service": self.service, "reason": "memory_pressure"},
                level=logging.WARNING,
            )
        return bool(ok)

    def start_monitor(self) -> None:
        """Start the background idle-unload monitor thread."""
        if self.idle_s <= 0 or self._thread is not None:
            return
        if not self.available():
            _log_lifecycle(
                "monitor_skipped",
                {"service": self.service, "reason": "manager unavailable"},
                level=logging.DEBUG,
            )
            return
        self._stop_evt = threading.Event()
        self._thread = threading.Thread(
            target=self._monitor, daemon=True,
            name="openskydive-model-idle")
        self._thread.start()
        _log_lifecycle(
            "monitor_started",
            {"service": self.service, "idle_s": self.idle_s,
             "poll_s": self.poll_s},
            level=logging.INFO,
        )

    def _monitor(self) -> None:
        evt = self._stop_evt
        while evt is not None and not evt.wait(self.poll_s):
            try:
                if not self.check_memory_pressure():
                    self.check_idle()
            except Exception as exc:
                _log_lifecycle(
                    "monitor_error",
                    {"service": self.service, "error": _safe_text(exc)},
                    level=logging.WARNING,
                )

    def shutdown(self, stop_service: bool = True) -> None:
        """App exit: stop the monitor and unload the model."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        _log_lifecycle(
            "shutdown",
            {"service": self.service, "stop_service": bool(stop_service)},
            level=logging.INFO,
        )
        evt = self._stop_evt
        if evt is not None:
            evt.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if stop_service and self.available() and self.active():
            if self._runner("stop"):
                _log_lifecycle(
                    "unloaded",
                    {"service": self.service, "reason": "app_exit"},
                    level=logging.INFO,
                )
                self._log("app exit — model unloaded (service stopped)")
                self._set_status("model unloaded — app exit",
                                 "idle-unloaded")
            else:
                _log_lifecycle(
                    "stop_failed",
                    {"service": self.service, "reason": "app_exit"},
                    level=logging.WARNING,
                )


# -- module singleton ----------------------------------------------------
_lock = threading.Lock()
_manager: ServerIdleManager | None = None
_idle_override: float | None = None


def configure(idle_s: float | None = None) -> None:
    """CLI/settings override for the idle-unload timeout (seconds)."""
    global _idle_override
    if idle_s is None:
        return
    _idle_override = float(idle_s)
    if _manager is not None:
        _manager.idle_s = float(idle_s)
    _log_lifecycle(
        "configured",
        {"idle_s": float(idle_s)},
        level=logging.DEBUG,
    )


def get_server_manager() -> ServerIdleManager:
    """Shared manager singleton (registers app-exit unload)."""
    global _manager
    with _lock:
        if _manager is None:
            idle_s = _idle_override
            if idle_s is None:
                idle_s = _env_float("OPENSKYDIVE_IDLE_UNLOAD_S",
                                    DEFAULT_IDLE_UNLOAD_S)
            _manager = ServerIdleManager(idle_s=idle_s)
            atexit.register(
                lambda mgr=_manager: mgr.shutdown(
                    stop_service=mgr._started_by_us))
        return _manager


def reset_singleton_for_tests() -> None:
    global _manager, _idle_override
    with _lock:
        _manager = None
        _idle_override = None


def touch_activity() -> None:
    """Mark app activity (called per instruction/step)."""
    if _manager is not None:
        _manager.touch()


def model_status():
    """(text, kind) describing the local model lifecycle for the UI.
    Returns (None, "") when no managed model lifecycle is active."""
    mgr = _manager
    if mgr is None:
        return None, ""
    return mgr.status_text, mgr.status_kind


def begin_activity() -> None:
    """An instruction started (suppresses idle unload while running)."""
    if _manager is not None:
        _manager.begin()


def end_activity() -> None:
    """An instruction finished (idle timer restarts)."""
    if _manager is not None:
        _manager.end()
