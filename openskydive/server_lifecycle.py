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
import os
import socket
import subprocess
import threading
import time
from urllib.parse import urlparse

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
    (the upstream Dexter server only binds after loading weights)."""
    try:
        u = urlparse(url)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "wss" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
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
        self.status_text = text
        self.status_kind = kind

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
            return False
        with self._lock:
            self.last_activity = self._clock()
            if self.active():
                self._set_status("model loaded", "loaded")
                return True
        # An externally-started server already listening is fine even
        # if systemd reports inactive — do not try to start another.
        if ready is not None:
            try:
                if ready():
                    self._set_status("model loaded", "loaded")
                    self.touch()
                    return True
            except Exception:
                pass
        if self.min_load_gpu_mb > 0:
            try:
                gfree = self._gpu_free()
            except Exception:
                gfree = None
            if gfree is not None and gfree < self.min_load_gpu_mb:
                self._log(
                    f"insufficient free GPU memory for model "
                    f"({gfree:.0f} MB free < {self.min_load_gpu_mb:g} MB "
                    f"required) — not loading")
                self._set_status(
                    f"model not loaded — low GPU memory "
                    f"({gfree:.0f} MB free)", "blocked")
                return False
        self._log(f"starting {self.service} (loading model)")
        self._set_status("model loading…", "loading")
        if not self._runner("start"):
            self._log("failed to start service")
            self._set_status("model not loaded — service start failed",
                             "blocked")
            return False
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        check = ready or self._ready
        while time.monotonic() < deadline:
            if self.active():
                # systemd is-active is true right after process start
                # (Type=simple); a supplied readiness probe waits for
                # the websocket port / handshake.
                if check is None:
                    self._log("model loaded")
                    self._set_status("model loaded", "loaded")
                    return True
                try:
                    if check():
                        self._log("model loaded")
                        self._set_status("model loaded", "loaded")
                        return True
                except Exception:
                    pass
            time.sleep(0.25)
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
            self._log(f"app idle for {self.idle_s:g}s — "
                      f"unloading model (stopping {self.service})")
            ok = self._runner("stop")
            if ok:
                self._log("model unloaded (memory freed)")
                self._set_status(
                    f"model unloaded — idle {self.idle_s:g}s",
                    "idle-unloaded")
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
        self._log(f"memory pressure: {reason} — unloading model")
        ok = self._runner("stop")
        if ok:
            self._log("model unloaded (memory freed)")
            self._set_status(f"model unloaded — {reason}",
                             "memory-unloaded")
        return bool(ok)

    def start_monitor(self) -> None:
        """Start the background idle-unload monitor thread."""
        if self.idle_s <= 0 or self._thread is not None:
            return
        if not self.available():
            return
        self._stop_evt = threading.Event()
        self._thread = threading.Thread(
            target=self._monitor, daemon=True,
            name="openskydive-model-idle")
        self._thread.start()

    def _monitor(self) -> None:
        evt = self._stop_evt
        while evt is not None and not evt.wait(self.poll_s):
            try:
                if not self.check_memory_pressure():
                    self.check_idle()
            except Exception:
                pass

    def shutdown(self, stop_service: bool = True) -> None:
        """App exit: stop the monitor and unload the model."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        evt = self._stop_evt
        if evt is not None:
            evt.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if stop_service and self.available() and self.active():
            if self._runner("stop"):
                self._log("app exit — model unloaded (service stopped)")
                self._set_status("model unloaded — app exit",
                                 "idle-unloaded")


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
            atexit.register(_manager.shutdown)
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
