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

from .frames import BackendUnavailable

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
        raise BackendUnavailable("xkb_context_new failed")
    km = None
    try:
        for model in (b"pc105", b"pc104", b"generic"):
            rules = RuleNames(b"evdev", model, b"us", None, None)
            km = xkb.xkb_keymap_new_from_names(ctx, ctypes.byref(rules), 0)
            if km:
                break
        if not km:
            raise BackendUnavailable(
                "xkb_keymap_new_from_names failed (xkb rules data missing?)")
        text = xkb.xkb_keymap_get_as_string(km, 1)
        if not text:
            raise BackendUnavailable("xkb_keymap_get_as_string failed")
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
            raise BackendUnavailable(
                "wlvirtual requires WAYLAND_DISPLAY (not set).")
        sock_path = wd if "/" in wd else os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), wd)
        if not os.path.exists(sock_path):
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

    def _pump_until(self, cond, timeout: float = 10.0) -> bool:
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
            except OSError:
                return False
            for level, typ, adata in anc:
                if level == socket.SOL_SOCKET and typ == socket.SCM_RIGHTS:
                    self._fds.extend(array("i", adata[:len(adata) // 4 * 4]))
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
            raise BackendUnavailable(f"wlvirtual handshake failed: {exc}") from exc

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
        with self._lock:
            self._ensure_connected()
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
                    self._key(KEY_LEFTSHIFT, True)
                self._key(code, True)
                time.sleep(0.02)
                self._key(code, False)
                if shift:
                    self._key(KEY_LEFTSHIFT, False)
                    self._mods(0)
                time.sleep(0.01)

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
        with self._lock:
            self._ensure_connected()
            if modifiers:
                self._mods(modifiers)
            self._key(int(evdev_code), True)
            self._roundtrip()

    def key_up(self, evdev_code: int) -> None:
        with self._lock:
            self._ensure_connected()
            self._key(int(evdev_code), False)
            self._mods(0)

    @staticmethod
    def _key_plan(keys) -> tuple[list[tuple[int, int]], int, bool]:
        """Parse (mods[(evdev,mask)...], main_code, needs_shift). Pure."""
        keys = [str(k) for k in keys]
        if not keys:
            raise ValueError("no keys given")
        mods = []
        main = keys[-1]
        for m in keys[:-1]:
            if m.lower() not in _MODIFIERS:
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
            raise ValueError(f"unsupported key for wlvirtual: {main!r}")
        return mods, code, shift

    def press_key(self, keys) -> None:
        mods, code, shift = self._key_plan(keys)  # validate before connecting
        with self._lock:
            self._ensure_connected()
            mask = sum(m for _c, m in mods) | (1 if shift else 0)
            if shift:
                self._mods(mask)
                self._key(KEY_LEFTSHIFT, True)
            else:
                self._mods(mask)
            for evdev_code, _mask in mods:
                self._key(evdev_code, True)
            self._key(code, True)
            time.sleep(0.02)
            self._key(code, False)
            for evdev_code, _mask in reversed(mods):
                self._key(evdev_code, False)
            if shift:
                self._key(KEY_LEFTSHIFT, False)
            self._mods(0)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
