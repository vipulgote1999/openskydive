"""Global (unfocused) Escape watcher via XGrabKey on the root window.

XRecord passive recording (ctypes) was prototyped first but never
delivered device events under Xvfb in any range variant; the root-window
key grab with GrabModeSync + XAllowEvents(ReplayKeyboard) proved live:
two xdotool Escape presses are both captured, and the replay lets the
focused app still receive the key. Active only while an instruction
runs; best-effort everywhere — failures degrade to the focused-terminal
KeyWatcher and the overlay stop button, never crash a session.
"""
from __future__ import annotations

import ctypes
import os
import select
import threading

from .frames import BackendUnavailable

_ESCAPE_KEYSYM = 0xFF1B
_ANY_MODIFIER = 1 << 15
# Toggle shortcut (F7 third leg: same shortcut starts/stops): Ctrl+Shift+O.
TOGGLE_KEYSYM = 0x6F  # 'o'
TOGGLE_MODIFIERS = (1 << 0) | (1 << 2)  # ShiftMask | ControlMask
_GRAB_MODE_SYNC = 1
_REPLAY_KEYBOARD = 3
_KEY_PRESS = 2
_KEY_RELEASE = 3
_EVENT_SIZE = 192
_KEYCODE_OFFSET = 84


def parse_xevent(raw: bytes) -> tuple[int, int]:
    """(type, keycode) from a raw XEvent buffer (LP64 layout)."""
    etype = int.from_bytes(raw[0:4], "little", signed=True)
    return etype, raw[_KEYCODE_OFFSET]


class GlobalGrabWatcher(threading.Thread):
    """Grabs Escape on the X root window and feeds session.handle_key."""

    def __init__(self, session, keysym=_ESCAPE_KEYSYM,
                 modifiers=_ANY_MODIFIER, on_press=None):
        super().__init__(daemon=True, name="openskydive-global-grab")
        self.session = session
        self._keysym = keysym
        self._modifiers = modifiers
        if on_press is not None:
            self._on_press = on_press
        elif keysym == _ESCAPE_KEYSYM:
            self._on_press = lambda: session.handle_key("Escape")
        else:
            self._on_press = lambda: session.toggle()
        self._halt = threading.Event()
        self.error: str | None = None
        self._x11 = None
        self._dpy = None
        self._root = 0
        self._esc_keycode = 9
        self._err_handler = None

    # -- lifecycle -------------------------------------------------------
    def start_watching(self) -> bool:
        if not os.environ.get("DISPLAY"):
            self.error = "no DISPLAY for X11 global grab"
            return False
        try:
            # Runtime soname first: plain libX11.so needs libx11-dev.
            try:
                self._x11 = ctypes.CDLL("libX11.so.6")
            except OSError:
                self._x11 = ctypes.CDLL("libX11.so")
        except OSError as exc:
            self.error = f"libX11 unavailable: {exc}"
            return False
        x11 = self._x11
        try:
            x11.XInitThreads()
        except Exception:
            pass
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        # Survive BadAccess etc. instead of the default fatal X handler.
        errh = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        self._err_handler = errh(lambda d, e: 0)
        x11.XSetErrorHandler.argtypes = [errh]
        x11.XSetErrorHandler(self._err_handler)
        self._dpy = x11.XOpenDisplay(None)
        if not self._dpy:
            self.error = "XOpenDisplay failed"
            return False
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._root = x11.XDefaultRootWindow(self._dpy)
        self._esc_keycode = x11.XKeysymToKeycode(self._dpy, self._keysym) or 9
        x11.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint,
                                  ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        x11.XGrabKey(self._dpy, self._esc_keycode, self._modifiers, self._root, 0,
                     _GRAB_MODE_SYNC, _GRAB_MODE_SYNC)
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync(self._dpy, 0)
        self.start()
        return True

    def stop_watching(self) -> None:
        self._halt.set()
        if self.is_alive():
            self.join(timeout=2.0)

    # -- thread body: owns the display connection -------------------------
    def run(self) -> None:
        x11 = self._x11
        try:
            x11.XConnectionNumber.restype = ctypes.c_int
            x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
            fd = x11.XConnectionNumber(self._dpy)
            x11.XPending.restype = ctypes.c_int
            x11.XPending.argtypes = [ctypes.c_void_p]
            x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            x11.XAllowEvents.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong]
            x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            buf = ctypes.create_string_buffer(_EVENT_SIZE)
            while not self._halt.is_set():
                ready, _, _ = select.select([fd], [], [], 0.1)
                if not ready:
                    continue
                while x11.XPending(self._dpy) > 0:
                    x11.XNextEvent(self._dpy, buf)
                    etype, keycode = parse_xevent(buf.raw)
                    if etype == _KEY_PRESS and keycode == self._esc_keycode:
                        self._on_press()
                    if etype in (_KEY_PRESS, _KEY_RELEASE):
                        # Sync grab froze the keyboard; replay it onward.
                        x11.XAllowEvents(self._dpy, _REPLAY_KEYBOARD, 0)
                        x11.XSync(self._dpy, 0)
        except Exception as exc:  # never take the session down
            self.error = str(exc)
        finally:
            try:
                x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                            ctypes.c_uint, ctypes.c_ulong]
                x11.XUngrabKey(self._dpy, self._esc_keycode, _ANY_MODIFIER, self._root)
                x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
                x11.XCloseDisplay(self._dpy)
            except Exception:
                pass


def start_global_watcher(session, **kwargs) -> GlobalGrabWatcher | None:
    """Best-effort start; returns None (with .error on the watcher lost)
    when X11 global grab is unavailable — callers just proceed."""
    watcher = GlobalGrabWatcher(session, **kwargs)
    return watcher if watcher.start_watching() else None


def start_toggle_watcher(session) -> GlobalGrabWatcher | None:
    """Ctrl+Shift+O toggle (F7): same shortcut starts/stops the session.
    Best-effort like start_global_watcher; None when unavailable."""
    return start_global_watcher(session, keysym=TOGGLE_KEYSYM,
                                modifiers=TOGGLE_MODIFIERS)
