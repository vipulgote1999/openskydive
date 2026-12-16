"""Pure-Python Wayland virtual-pointer client (fallback pointer path).

Speaks zwlr_virtual_pointer_v1 directly over the compositor socket:
binds wl_seat + zwlr_virtual_pointer_manager_v1, creates a virtual
pointer, then motion/button/axis events. Used by WaylandInputBackend
whenever ydotool is absent (with wtype or wlvirtual keyboards), so
Wayland pointer input needs no external binary either.

motion_to() uses motion_absolute with the wl_output mode extent
(fallback 1280x720), so targeting does not depend on the initial
pointer position. Positions were previously tracked relative to an assumed start (output centre,
640x360 default — sway/headless default): motion_to() sends relative
deltas from the tracked position, so absolute accuracy depends on
that initial assumption. Live-verified under headless sway by click
focus-transfer between two foot windows.
"""
from __future__ import annotations

import os
import socket
import struct
import threading
import time

from . import logging_utils as _logging
from .frames import BackendUnavailable
from .wlvirtual import _parse_string, _u32, _wstring

BTN_LEFT = 272
BTN_RIGHT = 273
_BTN_MIDDLE = 274


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("wlpointer", event, data or {}, level=level)
    except Exception:
        pass


def _error_fields(exc: BaseException) -> dict:
    try:
        message = f"{type(exc).__name__}: {exc}"
    except Exception:
        message = type(exc).__name__
    return {"error_type": type(exc).__name__, "error": message}


def _errors_fields(errors: list[BaseException]) -> list[dict]:
    return [_error_fields(exc) for exc in errors]


def _duration(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 3)


def select_output(outputs: dict, want_name: str | None) -> int | None:
    """Pick a bound wl_output object id by name (or first bound)."""
    if not outputs:
        return None
    if want_name:
        for oid, (name, _size) in outputs.items():
            if name == want_name:
                return oid
    return next(iter(outputs))


class WlVirtualPointerClient:
    def __init__(self, start: tuple[int, int] = (640, 360)):
        wd = os.environ.get("WAYLAND_DISPLAY")
        if not wd:
            _log("connect_rejected", {
                "reason": "missing_wayland_display",
            }, level="WARNING")
            raise BackendUnavailable(
                "wlvirtual pointer requires WAYLAND_DISPLAY (not set).")
        sock_path = wd if "/" in wd else os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), wd)
        if not os.path.exists(sock_path):
            _log("connect_rejected", {
                "reason": "socket_not_found",
                "socket_path": sock_path,
            }, level="WARNING")
            raise BackendUnavailable(f"Wayland socket not found: {sock_path}")
        self._sock_path = sock_path
        self._pos = (int(start[0]), int(start[1]))
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 2
        self._globals: dict[int, tuple[str, int]] = {}
        self._sync_done = False
        self._cb_id = -1
        self._reg_id = -1
        self._display_error: str | None = None
        self._seat_id = -1
        self._mgr_id = -1
        self._ptr_id = -1
        self._output_id = -1
        self._extent = (1280, 720)
        self._outputs: dict[int, list] = {}
        self._t0 = 0.0
        self._lock = threading.RLock()
        self._held_buttons: list[int] = []
        self.last_cleanup_errors: list[Exception] = []

    def _ensure_held_state(self) -> None:
        if not hasattr(self, "_held_buttons"):
            self._held_buttons = []
        if not hasattr(self, "last_cleanup_errors"):
            self.last_cleanup_errors = []

    @property
    def held_buttons(self) -> list[int]:
        self._ensure_held_state()
        return list(self._held_buttons)

    # -- wire helpers (mirrors wlvirtual client) ---------------------------
    def _alloc(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _send(self, obj: int, opcode: int, args: bytes = b"") -> None:
        data = struct.pack("<II", obj, ((8 + len(args)) << 16) | opcode) + args
        self._sock.sendall(data)

    def _parse(self, obj: int, opcode: int, raw: bytes) -> None:
        if obj == self._reg_id and opcode == 0 and len(raw) >= 8:
            name = struct.unpack_from("<I", raw, 0)[0]
            ln = struct.unpack_from("<I", raw, 4)[0]
            iface = raw[8:8 + ln - 1].decode()
            off = 8 + ((ln + 3) // 4) * 4
            ver = struct.unpack_from("<I", raw, off)[0] if off + 4 <= len(raw) else 0
            self._globals[name] = (iface, ver)
        elif obj == self._cb_id and opcode == 0:
            self._sync_done = True
        elif opcode == 1 and obj in self._outputs and len(raw) >= 12:
            _flags, mw, mh = struct.unpack_from("<Iii", raw, 0)
            if mw > 0 and mh > 0:
                self._outputs[obj][1] = (mw, mh)
                if obj == self._output_id:
                    self._extent = (mw, mh)
        elif opcode == 2 and obj in self._outputs and len(raw) >= 4:
            name, _off = _parse_string(raw, 0)
            self._outputs[obj][0] = name
        elif obj == 1 and opcode == 0 and len(raw) >= 8:
            err_obj, err_code = struct.unpack_from("<II", raw, 0)
            msg = ""
            if len(raw) > 8:
                ln = struct.unpack_from("<I", raw, 8)[0]
                msg = raw[12:12 + ln - 1].decode(errors="replace")
            self._display_error = (
                f"compositor error on object {err_obj} code {err_code}: {msg}")
            _log("compositor_error", {
                "object": err_obj,
                "code": err_code,
                "message": msg[:500],
            }, level="WARNING")

    def _pump_until(self, cond, timeout: float = 10.0) -> bool:
        started = time.monotonic()
        self._sock.settimeout(0.5)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond() or self._display_error:
                return cond()
            try:
                data = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                _log("pump_error", {
                    "reason": "recv_error",
                    "timeout_s": timeout,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="DEBUG")
                return False
            if not data:
                _log("pump_error", {
                    "reason": "connection_closed",
                    "timeout_s": timeout,
                    "duration_ms": _duration(started),
                }, level="DEBUG")
                return False
            self._buf += data
            while len(self._buf) >= 8:
                obj, size_op = struct.unpack_from("<II", self._buf, 0)
                size, opcode = size_op >> 16, size_op & 0xFFFF
                if size < 8 or len(self._buf) < size:
                    break
                raw = bytes(self._buf[8:size])
                del self._buf[:size]
                self._parse(obj, opcode, raw)
        result = cond()
        if not result and not self._display_error:
            _log("pump_timeout", {
                "timeout_s": timeout,
                "sync_done": bool(getattr(self, "_sync_done", False)),
                "duration_ms": _duration(started),
            }, level="WARNING")
        return result

    def _ensure_connected(self) -> None:
        if self._sock is not None:
            return
        started = time.monotonic()
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self._sock_path)
        except OSError as exc:
            _log("connect_failed", {
                "reason": "socket_connect_failed",
                "socket_path": self._sock_path,
                "duration_ms": _duration(started),
                **_error_fields(exc),
            }, level="WARNING")
            raise BackendUnavailable(
                f"cannot connect to Wayland socket {self._sock_path}: {exc}") from exc
        self._sock = sock
        try:
            self._handshake()
        except BackendUnavailable as exc:
            _log("connect_failed", {
                "reason": "handshake_failed",
                "socket_path": self._sock_path,
                "duration_ms": _duration(started),
                **_error_fields(exc),
            }, level="WARNING")
            self.close()
            raise
        except Exception as exc:
            _log("connect_failed", {
                "reason": "handshake_error",
                "socket_path": self._sock_path,
                "duration_ms": _duration(started),
                **_error_fields(exc),
            }, level="WARNING")
            self.close()
            raise BackendUnavailable(
                f"wlvirtual pointer handshake failed: {exc}") from exc
        _log("connected", {
            "socket_path": self._sock_path,
            "duration_ms": _duration(started),
            "global_count": len(self._globals),
            "output_count": len(self._outputs),
            "extent": list(self._extent),
        }, level="INFO")

    def _handshake(self) -> None:
        self._cb_id = self._alloc()
        self._reg_id = self._alloc()
        self._send(1, 0, _u32(self._cb_id))    # wl_display.sync
        self._send(1, 1, _u32(self._reg_id))   # wl_display.get_registry
        self._pump_until(lambda: self._sync_done and len(self._globals) >= 2)
        if self._display_error:
            raise BackendUnavailable(self._display_error)
        seat = mgr = None
        for name, (iface, ver) in self._globals.items():
            if iface == "wl_seat":
                seat = (name, ver)
            elif iface == "zwlr_virtual_pointer_manager_v1":
                mgr = (name, ver)
        if seat is None or mgr is None:
            _log("handshake_failed", {
                "reason": "missing_protocol",
                "has_seat": seat is not None,
                "has_virtual_pointer_manager": mgr is not None,
            }, level="WARNING")
            raise BackendUnavailable(
                "compositor lacks wl_seat or "
                "zwlr_virtual_pointer_manager_v1 (virtual pointer unsupported)")
        self._seat_id = self._alloc()
        self._send(self._reg_id, 0, _u32(seat[0]) + _wstring("wl_seat") +
                   _u32(min(seat[1], 7)) + _u32(self._seat_id))
        self._mgr_id = self._alloc()
        self._send(self._reg_id, 0, _u32(mgr[0]) +
                   _wstring("zwlr_virtual_pointer_manager_v1") +
                   _u32(min(mgr[1], 2)) + _u32(self._mgr_id))
        for _name, (_iface, _ver) in list(self._globals.items()):
            if _iface == "wl_output":
                oid = self._alloc()
                self._outputs[oid] = [None, (1280, 720)]
                self._send(self._reg_id, 0, _u32(_name) + _wstring("wl_output") +
                           _u32(min(_ver, 4)) + _u32(oid))
        if self._outputs:
            self._cb_id = self._alloc()
            self._sync_done = False
            self._send(1, 0, _u32(self._cb_id))
            self._pump_until(lambda: self._sync_done, timeout=2)
            if self._display_error:
                raise BackendUnavailable(self._display_error)
            want = os.environ.get("OPENSKYDIVE_WAYLAND_OUTPUT", "").strip() or None
            chosen = select_output(self._outputs, want)
            if chosen is not None:
                self._output_id = chosen
                self._extent = self._outputs[chosen][1]
        self._ptr_id = self._alloc()
        self._send(self._mgr_id, 0, _u32(self._seat_id) + _u32(self._ptr_id))
        self._cb_id = self._alloc()
        self._sync_done = False
        self._send(1, 0, _u32(self._cb_id))
        self._pump_until(lambda: self._sync_done, timeout=3)
        if self._display_error:
            raise BackendUnavailable(self._display_error)
        if not self._sync_done:
            _log("handshake_failed", {
                "reason": "pointer_not_acknowledged",
            }, level="WARNING")
            raise BackendUnavailable(
                "compositor closed connection after create_virtual_pointer")
        self._t0 = time.monotonic()

    # -- pointer ops ---------------------------------------------------------
    def _ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def _motion_to_locked(self, x: int, y: int) -> None:
        # zwlr_virtual_pointer_v1.motion_absolute opcode 1: absolute
        # positioning within the output extent (no start assumption).
        w, h = self._extent
        ax = min(max(int(x), 0), max(w - 1, 0))
        ay = min(max(int(y), 0), max(h - 1, 0))
        self._send(self._ptr_id, 1,
                   _u32(self._ms()) + _u32(ax) + _u32(ay) + _u32(w) + _u32(h))
        self._pos = (ax, ay)

    def _button_locked(self, button: int, pressed: bool) -> None:
        # opcode 2: time, button, state (pressed=1, released=0)
        self._send(self._ptr_id, 2,
                   _u32(self._ms()) + _u32(button) + _u32(1 if pressed else 0))
        self._ensure_held_state()
        if pressed:
            if button not in self._held_buttons:
                self._held_buttons.append(button)
        elif button in self._held_buttons:
            self._held_buttons.remove(button)

    def release_all(self) -> list[tuple[str, object]]:
        """Idempotently release any mouse buttons still held down."""
        started = time.monotonic()
        self._ensure_held_state()
        buttons = list(self._held_buttons)
        self._held_buttons.clear()
        released: list[tuple[str, object]] = []
        errors: list[Exception] = []
        for button in reversed(buttons):
            try:
                # Direct send avoids changing tracking while iterating.
                self._send(self._ptr_id, 2,
                           _u32(self._ms()) + _u32(button) + _u32(0))
            except Exception as exc:
                errors.append(exc)
            released.append(("button", button))
        self.last_cleanup_errors = errors
        if errors:
            _log("cleanup_failed", {
                "action": "release_all",
                "released_count": len(released),
                "released": released,
                "error_count": len(errors),
                "errors": _errors_fields(errors),
                "duration_ms": _duration(started),
            }, level="WARNING")
        elif not released:
            _log("release_all", {
                "action": "release_all",
                "noop": True,
                "released_count": 0,
                "error_count": 0,
            }, level="DEBUG")
        else:
            _log("release_all", {
                "action": "release_all",
                "noop": False,
                "released_count": len(released),
                "released": released,
                "error_count": 0,
                "duration_ms": _duration(started),
            }, level="INFO")
        return released

    def let_go(self) -> list[tuple[str, object]]:
        released = self.release_all()
        _log("let_go", {
            "action": "let_go",
            "released_count": len(released),
            "released": released,
        }, level="DEBUG")
        return released

    def motion_to(self, x: int, y: int) -> None:
        started = time.monotonic()
        meta = {"action": "motion_to", "x": x, "y": y}
        try:
            with self._lock:
                self._ensure_connected()
                self._motion_to_locked(x, y)
        except BaseException as exc:
            _log("action_failed", {
                **meta,
                "duration_ms": _duration(started),
                **_error_fields(exc),
            }, level="WARNING")
            raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "pos": list(self._pos),
        }, level="INFO")

    def click_at(self, x: int, y: int, button: int = BTN_LEFT,
                 count: int = 1) -> None:
        started = time.monotonic()
        meta = {
            "action": "click_at",
            "x": x,
            "y": y,
            "button": button,
            "count": count,
        }
        with self._lock:
            try:
                self._ensure_connected()
                self._motion_to_locked(x, y)
                time.sleep(0.05)
            except BaseException as exc:
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            pressed = False
            failed = False
            try:
                for _ in range(max(1, count)):
                    self._button_locked(button, True)
                    pressed = True
                    time.sleep(0.05)
                    self._button_locked(button, False)
                    pressed = False
                    time.sleep(0.05)
            except BaseException as exc:
                failed = True
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            finally:
                if pressed:
                    try:
                        self._button_locked(button, False)
                    except Exception as exc:
                        self.last_cleanup_errors = [exc]
                        _log("cleanup_failed", {
                            "action": "click_at",
                            "phase": "release_button",
                            "button": button,
                            "errors": _errors_fields([exc]),
                        }, level="WARNING")
                        if not failed:
                            raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "cleanup_error_count": len(self.last_cleanup_errors),
        }, level="INFO")

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             button: int = BTN_LEFT) -> None:
        started = time.monotonic()
        meta = {
            "action": "drag",
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "button": button,
        }
        with self._lock:
            try:
                self._ensure_connected()
            except BaseException as exc:
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            # Approach the grab point in steps and settle: a direct
            # jump may not generate pointer-enter/focus on the target
            # surface before the press on some compositors.
            cx, cy = self._pos
            approach = max(1, max(abs(x1 - cx), abs(y1 - cy)) // 40)
            pressed = False
            failed = False
            try:
                for i in range(1, approach + 1):
                    self._motion_to_locked(cx + (x1 - cx) * i // approach,
                                           cy + (y1 - cy) * i // approach)
                    time.sleep(0.02)
                time.sleep(0.2)
                self._button_locked(button, True)
                pressed = True
                time.sleep(0.05)
                # Stream intermediate motions: compositors' drag grabs
                # track motion events while held; a single jump can be
                # treated as click+release at the destination.
                steps = max(1, max(abs(x2 - x1), abs(y2 - y1)) // 20)
                for i in range(1, steps + 1):
                    self._motion_to_locked(x1 + (x2 - x1) * i // steps,
                                           y1 + (y2 - y1) * i // steps)
                    time.sleep(0.02)
                time.sleep(0.05)
                self._button_locked(button, False)
                pressed = False
            except BaseException as exc:
                failed = True
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            finally:
                if pressed:
                    try:
                        self._button_locked(button, False)
                    except Exception as exc:
                        self.last_cleanup_errors = [exc]
                        _log("cleanup_failed", {
                            "action": "drag",
                            "phase": "release_button",
                            "button": button,
                            "errors": _errors_fields([exc]),
                        }, level="WARNING")
                        if not failed:
                            raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "cleanup_error_count": len(self.last_cleanup_errors),
        }, level="INFO")

    def scroll(self, direction: str, amount: int = 3) -> None:
        started = time.monotonic()
        meta = {
            "action": "scroll",
            "direction": direction,
            "amount": amount,
        }
        try:
            with self._lock:
                self._ensure_connected()
                # axis opcode 3: time, axis (0=vertical), value fixed 24.8
                value = int(amount) * 120 * 256
                if direction == "up":
                    value = -value
                self._send(self._ptr_id, 3,
                           _u32(self._ms()) + _u32(0) + struct.pack("<i", value))
        except BaseException as exc:
            _log("action_failed", {
                **meta,
                "duration_ms": _duration(started),
                **_error_fields(exc),
            }, level="WARNING")
            raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
        }, level="INFO")

    def close(self) -> None:
        try:
            self.release_all()
        except Exception as exc:
            _log("cleanup_failed", {
                "action": "close",
                "phase": "release_all",
                **_error_fields(exc),
            }, level="WARNING")
        sock = getattr(self, "_sock", None)
        if sock is not None:
            try:
                sock.close()
            except Exception as exc:
                _log("cleanup_failed", {
                    "action": "close",
                    "phase": "socket_close",
                    **_error_fields(exc),
                }, level="WARNING")
            self._sock = None
        _log("closed", {"had_socket": sock is not None}, level="DEBUG")
