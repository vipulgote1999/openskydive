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

from .frames import BackendUnavailable
from .wlvirtual import _parse_string, _u32, _wstring

BTN_LEFT = 272
BTN_RIGHT = 273
_BTN_MIDDLE = 274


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
            raise BackendUnavailable(
                "wlvirtual pointer requires WAYLAND_DISPLAY (not set).")
        sock_path = wd if "/" in wd else os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), wd)
        if not os.path.exists(sock_path):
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

    def _pump_until(self, cond, timeout: float = 10.0) -> bool:
        self._sock.settimeout(0.5)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond() or self._display_error:
                return cond()
            try:
                data = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return False
            if not data:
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
        return cond()

    def _ensure_connected(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self._sock_path)
        except OSError as exc:
            raise BackendUnavailable(
                f"cannot connect to Wayland socket {self._sock_path}: {exc}") from exc
        self._sock = sock
        try:
            self._handshake()
        except BackendUnavailable:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BackendUnavailable(
                f"wlvirtual pointer handshake failed: {exc}") from exc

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

    def motion_to(self, x: int, y: int) -> None:
        with self._lock:
            self._ensure_connected()
            self._motion_to_locked(x, y)

    def click_at(self, x: int, y: int, button: int = BTN_LEFT,
                 count: int = 1) -> None:
        with self._lock:
            self._ensure_connected()
            self._motion_to_locked(x, y)
            time.sleep(0.05)
            for _ in range(max(1, count)):
                self._button_locked(button, True)
                time.sleep(0.05)
                self._button_locked(button, False)
                time.sleep(0.05)

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             button: int = BTN_LEFT) -> None:
        with self._lock:
            self._ensure_connected()
            # Approach the grab point in steps and settle: a direct
            # jump may not generate pointer-enter/focus on the target
            # surface before the press on some compositors.
            cx, cy = self._pos
            approach = max(1, max(abs(x1 - cx), abs(y1 - cy)) // 40)
            for i in range(1, approach + 1):
                self._motion_to_locked(cx + (x1 - cx) * i // approach,
                                       cy + (y1 - cy) * i // approach)
                time.sleep(0.02)
            time.sleep(0.2)
            self._button_locked(button, True)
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

    def scroll(self, direction: str, amount: int = 3) -> None:
        with self._lock:
            self._ensure_connected()
            # axis opcode 3: time, axis (0=vertical), value fixed 24.8
            value = int(amount) * 120 * 256
            if direction == "up":
                value = -value
            self._send(self._ptr_id, 3,
                       _u32(self._ms()) + _u32(0) + struct.pack("<i", value))

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
