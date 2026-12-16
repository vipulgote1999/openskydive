"""Pure-Python Wayland virtual-keyboard client (fallback input path).

Speaks the Wayland wire protocol directly over the compositor socket:
binds wl_seat + zwp_virtual_keyboard_manager_v1, uploads an xkb keymap
generated locally via libxkbcommon (evdev/pc105/us), then sends key
events with RAW evdev keycodes (live-proven under headless sway —
adding +8, as for xkb keycodes, types garbage).

Used by WaylandInputBackend when neither ydotool nor wtype is present,
so Wayland typing works with zero external input binaries (still
requires a compositor that permits virtual keyboards, e.g. wlroots).
The connection is lazy (first use) and reused under a lock.
"""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
from array import array

from . import logging_utils as _logging
from .frames import BackendUnavailable


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("wlvirtual", event, data or {}, level=level)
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


def _text_fields(text: object) -> dict:
    data: dict = {
        "text_chars": len(text) if isinstance(text, str) else None,
        "text_type": type(text).__name__,
    }
    if isinstance(text, str) and _logging.bodies_enabled():
        data["text"] = _logging.sanitize_payload(text)
    return data


def _safe_keys(keys: object) -> list[str] | None:
    if isinstance(keys, (list, tuple)):
        try:
            return [str(k) for k in keys]
        except Exception:
            return None
    return None


def _duration(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 3)

EVDEV: dict[str, int] = {}
for _i, _c in enumerate("qwertyuiop"):
    EVDEV[_c] = 16 + _i
for _i, _c in enumerate("asdfghjkl"):
    EVDEV[_c] = 30 + _i
for _i, _c in enumerate("zxcvbnm"):
    EVDEV[_c] = 44 + _i
for _i, _c in enumerate("1234567890"):
    EVDEV[_c] = 2 + _i
EVDEV.update({" ": 57, "-": 12, "=": 13, ".": 52, "/": 53, "\\": 43,
              ";": 39, "'": 40, ",": 51, "[": 26, "]": 27, "`": 41})

SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
           "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
           ">": ".", "<": ",", "?": "/", ":": ";", '"': "'", "|": "\\",
           "{": "[", "}": "]", "~": "`"}

KEY_RETURN = 28
KEY_LEFTSHIFT = 42

_MODIFIERS = {"shift": (42, 1), "ctrl": (29, 4), "control": (29, 4),
              "alt": (56, 8), "super": (125, 64)}
_KEY_NAMES = {"Return": 28, "Escape": 1, "Tab": 15, "BackSpace": 14,
              "Delete": 111, "space": 57, "Up": 103, "Down": 108,
              "Left": 105, "Right": 106}
_KEY_NAMES.update({f"F{i}": 58 + i for i in range(1, 13)})


def _u32(x: int) -> bytes:
    return struct.pack("<I", x)


def _wstring(s: str) -> bytes:
    b = s.encode() + b"\x00"
    pad = (4 - len(b) % 4) % 4
    return _u32(len(b)) + b + b"\x00" * pad


def _parse_string(raw: bytes, off: int) -> tuple[str, int]:
    ln = struct.unpack_from("<I", raw, off)[0]
    text = raw[off + 4:off + 4 + ln - 1].decode()
    return text, off + 4 + ((ln + 3) // 4) * 4


def generate_keymap() -> bytes:
    """Generate an xkb text keymap (evdev/pc105/us) via libxkbcommon."""
    import ctypes
    try:
        xkb = ctypes.CDLL("libxkbcommon.so.0")
    except OSError:
        try:
            xkb = ctypes.CDLL("libxkbcommon.so")
        except OSError as exc:
            _log("keymap_failed", {
                "reason": "libxkbcommon_unavailable",
                **_error_fields(exc),
            }, level="WARNING")
            raise BackendUnavailable(
                "libxkbcommon unavailable (needed to generate the "
                "wlvirtual keymap; install libxkbcommon + xkb rules data)") from exc

    class RuleNames(ctypes.Structure):
        _fields_ = [("rules", ctypes.c_char_p), ("model", ctypes.c_char_p),
                    ("layout", ctypes.c_char_p), ("variant", ctypes.c_char_p),
                    ("options", ctypes.c_char_p)]

    xkb.xkb_context_new.restype = ctypes.c_void_p
    xkb.xkb_context_new.argtypes = [ctypes.c_int]
    xkb.xkb_keymap_new_from_names.restype = ctypes.c_void_p
    xkb.xkb_keymap_new_from_names.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(RuleNames), ctypes.c_int]
    xkb.xkb_keymap_get_as_string.restype = ctypes.c_char_p
    xkb.xkb_keymap_get_as_string.argtypes = [ctypes.c_void_p, ctypes.c_int]
    xkb.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
    xkb.xkb_context_unref.argtypes = [ctypes.c_void_p]
    ctx = xkb.xkb_context_new(0)
    if not ctx:
        _log("keymap_failed", {"reason": "xkb_context_new_failed"},
             level="WARNING")
        raise BackendUnavailable("xkb_context_new failed")
    km = None
    try:
        for model in (b"pc105", b"pc104", b"generic"):
            rules = RuleNames(b"evdev", model, b"us", None, None)
            km = xkb.xkb_keymap_new_from_names(ctx, ctypes.byref(rules), 0)
            if km:
                break
        if not km:
            _log("keymap_failed", {"reason": "xkb_keymap_new_failed"},
                 level="WARNING")
            raise BackendUnavailable(
                "xkb_keymap_new_from_names failed (xkb rules data missing?)")
        text = xkb.xkb_keymap_get_as_string(km, 1)
        if not text:
            _log("keymap_failed", {"reason": "xkb_keymap_get_as_string_failed"},
                 level="WARNING")
            raise BackendUnavailable("xkb_keymap_get_as_string failed")
        _log("keymap_generated", {"bytes": len(text)}, level="DEBUG")
        return text
    finally:
        if km:
            xkb.xkb_keymap_unref(km)
        xkb.xkb_context_unref(ctx)


class WlVirtualKeyboardClient:
    """Lazy Wayland virtual-keyboard connection (thread-safe sequences)."""

    def __init__(self):
        wd = os.environ.get("WAYLAND_DISPLAY")
        if not wd:
            _log("connect_rejected", {
                "reason": "missing_wayland_display",
            }, level="WARNING")
            raise BackendUnavailable(
                "wlvirtual requires WAYLAND_DISPLAY (not set).")
        sock_path = wd if "/" in wd else os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), wd)
        if not os.path.exists(sock_path):
            _log("connect_rejected", {
                "reason": "socket_not_found",
                "socket_path": sock_path,
            }, level="WARNING")
            raise BackendUnavailable(f"Wayland socket not found: {sock_path}")
        self._sock_path = sock_path
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._fds: list[int] = []
        self._next_id = 2
        self._globals: dict[int, tuple[str, int]] = {}
        self._sync_done = False
        self._cb_id = -1
        self._reg_id = -1
        self._display_error: str | None = None
        self._seat_id = -1
        self._vk_mgr_id = -1
        self._vk_id = -1
        self._t0 = 0.0
        self._lock = threading.RLock()
        self._held_keys: list[int] = []
        self._held_mods: int = 0
        self.last_cleanup_errors: list[Exception] = []

    def _ensure_held_state(self) -> None:
        if not hasattr(self, "_held_keys"):
            self._held_keys = []
        if not hasattr(self, "_held_mods"):
            self._held_mods = 0
        if not hasattr(self, "last_cleanup_errors"):
            self.last_cleanup_errors = []

    @property
    def held_keys(self) -> list[int]:
        self._ensure_held_state()
        return list(self._held_keys)

    # -- wire helpers ------------------------------------------------------
    def _alloc(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _send(self, obj: int, opcode: int, args: bytes = b"", fds=None) -> None:
        data = struct.pack("<II", obj, ((8 + len(args)) << 16) | opcode) + args
        if fds:
            self._sock.sendmsg(
                [data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", fds))])
        else:
            self._sock.sendall(data)

    def _parse(self, obj: int, opcode: int, raw: bytes) -> None:
        if obj == self._reg_id and opcode == 0 and len(raw) >= 8:
            name = struct.unpack_from("<I", raw, 0)[0]
            iface, off = _parse_string(raw, 4)
            ver = struct.unpack_from("<I", raw, off)[0] if off + 4 <= len(raw) else 0
            self._globals[name] = (iface, ver)
        elif obj == self._cb_id and opcode == 0:
            self._sync_done = True
        elif obj == 1 and opcode == 0 and len(raw) >= 8:
            err_obj, err_code = struct.unpack_from("<II", raw, 0)
            msg, _ = _parse_string(raw, 8) if len(raw) > 8 else ("", 0)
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
                data, anc, _, _ = self._sock.recvmsg(
                    4096, socket.CMSG_SPACE(4 * 4))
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
            for level, typ, adata in anc:
                if level == socket.SOL_SOCKET and typ == socket.SCM_RIGHTS:
                    self._fds.extend(array("i", adata[:len(adata) // 4 * 4]))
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
            raise BackendUnavailable(f"wlvirtual handshake failed: {exc}") from exc
        _log("connected", {
            "socket_path": self._sock_path,
            "duration_ms": _duration(started),
            "global_count": len(self._globals),
        }, level="INFO")

    def _handshake(self) -> None:
        self._cb_id = self._alloc()
        self._reg_id = self._alloc()
        self._send(1, 0, _u32(self._cb_id))    # wl_display.sync
        self._send(1, 1, _u32(self._reg_id))   # wl_display.get_registry
        self._pump_until(
            lambda: self._sync_done and len(self._globals) >= 2)
        if self._display_error:
            raise BackendUnavailable(self._display_error)
        seat_name = seat_ver = vk_name = vk_ver = None
        for name, (iface, ver) in self._globals.items():
            if iface == "wl_seat":
                seat_name, seat_ver = name, ver
            elif iface == "zwp_virtual_keyboard_manager_v1":
                vk_name, vk_ver = name, ver
        if seat_name is None or vk_name is None:
            _log("handshake_failed", {
                "reason": "missing_protocol",
                "has_seat": seat_name is not None,
                "has_virtual_keyboard_manager": vk_name is not None,
            }, level="WARNING")
            raise BackendUnavailable(
                "compositor lacks wl_seat or "
                "zwp_virtual_keyboard_manager_v1 (virtual keyboard unsupported)")
        self._seat_id = self._alloc()
        self._send(self._reg_id, 0, _u32(seat_name) + _wstring("wl_seat") +
                   _u32(min(seat_ver, 7)) + _u32(self._seat_id))
        self._vk_mgr_id = self._alloc()
        self._send(self._reg_id, 0, _u32(vk_name) +
                   _wstring("zwp_virtual_keyboard_manager_v1") +
                   _u32(min(vk_ver, 1)) + _u32(self._vk_mgr_id))
        keymap_data = generate_keymap()
        self._vk_id = self._alloc()
        self._send(self._vk_mgr_id, 0,
                   _u32(self._seat_id) + _u32(self._vk_id))
        mfd = os.memfd_create("openskydive-keymap")
        try:
            os.write(mfd, keymap_data)
            os.lseek(mfd, 0, 0)  # compositor reads from current offset
            self._send(self._vk_id, 0,
                       _u32(1) + _u32(len(keymap_data)), fds=[mfd])
        finally:
            os.close(mfd)
        self._cb_id = self._alloc()
        self._sync_done = False
        self._send(1, 0, _u32(self._cb_id))
        self._pump_until(lambda: self._sync_done, timeout=3)
        if self._display_error:
            raise BackendUnavailable(self._display_error)
        if not self._sync_done:
            _log("handshake_failed", {
                "reason": "keymap_not_acknowledged",
            }, level="WARNING")
            raise BackendUnavailable(
                "compositor closed connection after keymap upload "
                "(keymap rejected?)")
        self._t0 = time.monotonic()

    # -- typing ------------------------------------------------------------
    def _key(self, evdev_code: int, pressed: bool) -> None:
        ms = int((time.monotonic() - self._t0) * 1000)
        self._send(self._vk_id, 1, _u32(ms) + _u32(evdev_code) +
                   _u32(1 if pressed else 0))  # key opcode 1, raw evdev

    def _mods(self, depressed: int) -> None:
        self._send(self._vk_id, 2,
                   _u32(depressed) + _u32(0) + _u32(0) + _u32(0))

    def type_text(self, text: str) -> None:
        started = time.monotonic()
        meta = {"action": "type_text", **_text_fields(text)}
        with self._lock:
            self._ensure_connected()
            self._ensure_held_state()
            shift_down = False
            mods_dirty = False
            held_code: int | None = None
            failed = False
            try:
                for ch in text:
                    shift = False
                    if ch == "\n":
                        code = KEY_RETURN
                    elif ch == "\r":
                        continue
                    elif ch.isupper():
                        base = ch.lower()
                        if base not in EVDEV:
                            raise ValueError(f"unsupported character for wlvirtual: {ch!r}")
                        code, shift = EVDEV[base], True
                    elif ch in SHIFTED:
                        code, shift = EVDEV[SHIFTED[ch]], True
                    elif ch in EVDEV:
                        code = EVDEV[ch]
                    else:
                        raise ValueError(f"unsupported character for wlvirtual: {ch!r}")
                    if shift:
                        self._mods(1)
                        mods_dirty = True
                        shift_down = True
                        self._key(KEY_LEFTSHIFT, True)
                    held_code = code
                    self._key(code, True)
                    time.sleep(0.02)
                    self._key(code, False)
                    held_code = None
                    if shift:
                        self._key(KEY_LEFTSHIFT, False)
                        shift_down = False
                        self._mods(0)
                        mods_dirty = False
                    time.sleep(0.01)
            except BaseException as exc:
                failed = True
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            finally:
                errors: list[Exception] = []
                if held_code is not None:
                    try:
                        self._key(held_code, False)
                    except Exception as exc:
                        errors.append(exc)
                if shift_down:
                    try:
                        self._key(KEY_LEFTSHIFT, False)
                    except Exception as exc:
                        errors.append(exc)
                if mods_dirty or shift_down:
                    try:
                        self._mods(0)
                    except Exception as exc:
                        errors.append(exc)
                if errors:
                    self.last_cleanup_errors = errors
                    _log("cleanup_failed", {
                        "action": "type_text",
                        "error_count": len(errors),
                        "errors": _errors_fields(errors),
                    }, level="WARNING")
                    if not failed:
                        raise errors[0]
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "cleanup_error_count": len(self.last_cleanup_errors),
        }, level="INFO")

    def _roundtrip(self) -> None:
        """wl_display.sync roundtrip: guarantees prior requests on this
        connection are processed before returning (cross-connection
        ordering for e.g. modifier-held pointer drags)."""
        self._cb_id = self._alloc()
        self._sync_done = False
        self._send(1, 0, _u32(self._cb_id))
        self._pump_until(lambda: self._sync_done, timeout=3)

    def key_down(self, evdev_code: int, modifiers: int = 0) -> None:
        """Hold a key (raw evdev code) down until key_up(). Syncs after
        the press so other connections can rely on the modifier state."""
        started = time.monotonic()
        with self._lock:
            self._ensure_connected()
            self._ensure_held_state()
            code = int(evdev_code)
            meta = {
                "action": "key_down",
                "evdev_code": code,
                "modifiers": int(modifiers),
            }
            mods_set = False
            key_set = False
            try:
                if modifiers:
                    self._mods(modifiers)
                    mods_set = True
                    self._held_mods |= int(modifiers)
                self._key(code, True)
                key_set = True
                if code not in self._held_keys:
                    self._held_keys.append(code)
                self._roundtrip()
            except BaseException as exc:
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                if key_set:
                    try:
                        self._key(code, False)
                    except Exception as cleanup_exc:
                        _log("cleanup_failed", {
                            "action": "key_down",
                            "phase": "release_key",
                            **_error_fields(cleanup_exc),
                        }, level="WARNING")
                    if code in self._held_keys:
                        self._held_keys.remove(code)
                if mods_set:
                    try:
                        self._mods(0)
                    except Exception as cleanup_exc:
                        _log("cleanup_failed", {
                            "action": "key_down",
                            "phase": "clear_modifiers",
                            **_error_fields(cleanup_exc),
                        }, level="WARNING")
                    self._held_mods = 0
                raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "held_keys": len(self._held_keys),
            "held_mods": self._held_mods,
        }, level="INFO")

    def key_up(self, evdev_code: int) -> None:
        started = time.monotonic()
        with self._lock:
            self._ensure_connected()
            self._ensure_held_state()
            code = int(evdev_code)
            meta = {"action": "key_up", "evdev_code": code}
            failed = False
            errors: list[Exception] = []
            try:
                self._key(code, False)
            except BaseException as exc:
                failed = True
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            finally:
                if code in self._held_keys:
                    self._held_keys.remove(code)
                self._held_mods = 0
                try:
                    self._mods(0)
                except Exception as exc:
                    errors.append(exc)
                    self.last_cleanup_errors = errors
                    _log("cleanup_failed", {
                        "action": "key_up",
                        "phase": "clear_modifiers",
                        "errors": _errors_fields(errors),
                    }, level="WARNING")
                    if not failed:
                        raise
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "held_keys": len(self._held_keys),
            "held_mods": self._held_mods,
        }, level="INFO")

    def release_all(self) -> list[tuple[str, object]]:
        """Idempotently lift all keys held via key_down() and clear mods."""
        started = time.monotonic()
        self._ensure_held_state()
        released: list[tuple[str, object]] = []
        errors: list[Exception] = []
        keys = list(self._held_keys)
        self._held_keys.clear()
        mods = self._held_mods
        self._held_mods = 0
        # Do not open a new connection just to clean up.
        if getattr(self, "_sock", None) is None and not keys:
            _log("release_all", {
                "action": "release_all",
                "noop": True,
                "socket_connected": False,
                "released_count": 0,
                "mods": mods,
            }, level="DEBUG")
            return released
        for code in reversed(keys):
            try:
                self._key(int(code), False)
            except Exception as exc:
                errors.append(exc)
            released.append(("key", code))
        if mods:
            try:
                self._mods(0)
            except Exception as exc:
                errors.append(exc)
            released.append(("mods", mods))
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
        else:
            _log("release_all", {
                "action": "release_all",
                "noop": False,
                "socket_connected": getattr(self, "_sock", None) is not None,
                "released_count": len(released),
                "released": released,
                "mods": mods,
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

    @staticmethod
    def _key_plan(keys) -> tuple[list[tuple[int, int]], int, bool]:
        """Parse (mods[(evdev,mask)...], main_code, needs_shift). Pure."""
        keys = [str(k) for k in keys]
        if not keys:
            _log("key_plan_failed", {
                "action": "press_key",
                "reason": "no_keys",
                "keys": keys,
            }, level="WARNING")
            raise ValueError("no keys given")
        mods = []
        main = keys[-1]
        for m in keys[:-1]:
            if m.lower() not in _MODIFIERS:
                _log("key_plan_failed", {
                    "action": "press_key",
                    "reason": "unsupported_modifier",
                    "keys": keys,
                    "modifier": m,
                }, level="WARNING")
                raise ValueError(f"unsupported modifier for wlvirtual: {m!r}")
            mods.append(_MODIFIERS[m.lower()])
        shift = False
        if main in _KEY_NAMES:
            code = _KEY_NAMES[main]
        elif len(main) == 1 and main.lower() in EVDEV:
            code = EVDEV[main.lower()]
            shift = main.isupper()
        elif len(main) == 1 and main in SHIFTED:
            code = EVDEV[SHIFTED[main]]
            shift = True
        else:
            _log("key_plan_failed", {
                "action": "press_key",
                "reason": "unsupported_key",
                "keys": keys,
                "main_key": main,
            }, level="WARNING")
            raise ValueError(f"unsupported key for wlvirtual: {main!r}")
        return mods, code, shift

    def press_key(self, keys) -> None:
        started = time.monotonic()
        mods, code, shift = self._key_plan(keys)  # validate before connecting
        meta = {
            "action": "press_key",
            "keys": _safe_keys(keys),
            "modifier_count": len(mods),
            "main_code": code,
            "shift": shift,
        }
        with self._lock:
            self._ensure_connected()
            self._ensure_held_state()
            mask = sum(m for _c, m in mods) | (1 if shift else 0)
            mods_pressed: list[int] = []
            main_down = False
            shift_down = False
            mods_dirty = False
            failed = False
            try:
                if shift:
                    mods_dirty = True
                    self._mods(mask)
                    shift_down = True
                    self._key(KEY_LEFTSHIFT, True)
                else:
                    mods_dirty = True
                    self._mods(mask)
                for evdev_code, _mask in mods:
                    mods_pressed.append(evdev_code)
                    self._key(evdev_code, True)
                main_down = True
                self._key(code, True)
                time.sleep(0.02)
                self._key(code, False)
                main_down = False
                for evdev_code, _mask in reversed(mods):
                    self._key(evdev_code, False)
                    if evdev_code in mods_pressed:
                        mods_pressed.remove(evdev_code)
                if shift:
                    self._key(KEY_LEFTSHIFT, False)
                    shift_down = False
                self._mods(0)
                mods_dirty = False
            except BaseException as exc:
                failed = True
                _log("action_failed", {
                    **meta,
                    "duration_ms": _duration(started),
                    **_error_fields(exc),
                }, level="WARNING")
                raise
            finally:
                errors: list[Exception] = []
                if main_down:
                    try:
                        self._key(code, False)
                    except Exception as exc:
                        errors.append(exc)
                for evdev_code in reversed(mods_pressed):
                    try:
                        self._key(evdev_code, False)
                    except Exception as exc:
                        errors.append(exc)
                if shift_down:
                    try:
                        self._key(KEY_LEFTSHIFT, False)
                    except Exception as exc:
                        errors.append(exc)
                if mods_dirty or shift_down:
                    try:
                        self._mods(0)
                    except Exception as exc:
                        errors.append(exc)
                if errors:
                    self.last_cleanup_errors = errors
                    _log("cleanup_failed", {
                        "action": "press_key",
                        "error_count": len(errors),
                        "errors": _errors_fields(errors),
                    }, level="WARNING")
                    if not failed:
                        raise errors[0]
        _log("action_complete", {
            **meta,
            "duration_ms": _duration(started),
            "cleanup_error_count": len(self.last_cleanup_errors),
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
