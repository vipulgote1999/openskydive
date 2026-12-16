"""Global (unfocused) Escape watcher via XGrabKey on the root window.

XRecord passive recording (ctypes) was prototyped first but never
delivered device events under Xvfb in any range variant; the root-window
key grab with GrabModeSync + XAllowEvents(ReplayKeyboard) proved live:
two xdotool Escape presses are both captured, and the replay lets the
focused app still receive the key. Active only while an instruction
runs; best-effort everywhere — failures degrade to the focused-terminal
KeyWatcher and the overlay stop button, never crash a session.

The same watcher also carries the Ctrl+Shift+O session toggle and
the Ctrl+Space persistent-listening shortcut (toggle + push-to-talk;
see ListenToggleStateMachine / start_listen_watcher — including why
push-to-talk releases use Sync+replay rather than GrabModeAsync,
whose release delivery failed every Xvfb prototype).
"""
from __future__ import annotations

import ctypes
import os
import select
import threading
import time as _time

from .frames import BackendUnavailable

_ESCAPE_KEYSYM = 0xFF1B
_ANY_MODIFIER = 1 << 15
# Concrete modifier masks for the global Escape grab: plain Escape plus
# CapsLock / NumLock variants (LockMask=2, Mod2Mask=16). We must NOT
# use XGrabKey AnyModifier: it is a single request for every modifier
# combination and fails atomically with BadAccess if the window manager
# owns ANY Esc combo (metacity/Cinnamon bind Alt+Escape). Live :99 bug:
# watcher reported "started" but captured zero keys. Grabbing each mask
# separately lets a conflicting combo fail alone while plain Esc works.
_ESCAPE_GRAB_MASKS = (0, 1 << 1, 1 << 4, (1 << 1) | (1 << 4))


def _grab_masks_for(modifiers: int) -> tuple[int, ...]:
    """Modifier masks to XGrabKey. AnyModifier is expanded to concrete
    Esc lock-state variants; explicit shortcut modifiers pass through."""
    if modifiers == _ANY_MODIFIER:
        return _ESCAPE_GRAB_MASKS
    return (int(modifiers),)
# Toggle shortcut (F7 third leg: same shortcut starts/stops): Ctrl+Shift+O.
TOGGLE_KEYSYM = 0x6F  # 'o'
TOGGLE_MODIFIERS = (1 << 0) | (1 << 2)  # ShiftMask | ControlMask
# Listen shortcut: Ctrl+Space toggles persistent listening (or
# push-to-talk while held — see ListenToggleStateMachine).
LISTEN_KEYSYM = 0x20  # ' ' (XK_space)
LISTEN_MODIFIERS = 1 << 2  # ControlMask
GRAB_MODE_ASYNC = 0
GRAB_MODE_SYNC = 1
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


class ListenToggleStateMachine:
    """Pure press/release state machine for the Ctrl+Space listen
    shortcut (unit-testable without X11).

    Modes:
    - ``toggle`` (default): a fresh press starts listening when
      off, stops it when on. Releases never change state.
    - ``ptt`` (push-to-talk): a fresh press starts, the matching
      release stops. A stray release (no tracked press) is ignored.

    Both modes ignore auto-repeat presses while the key is already
    tracked as down (a held Ctrl+Space must not flicker toggle
    mode or re-fire start in PTT mode). The session's
    ``listening_active`` (when the session carries one) is the
    source of truth for on/off, so external changes — e.g.
    ``session.stop()`` clearing listening — never desync the next
    toggle press. Without a session, set ``on_start``/``on_stop``
    callbacks and the machine tracks state itself.
    """

    # X auto-repeat emits release+press pairs while a key is held
    # (live-verified on :0: PTT flickered ~1x/s). A press within
    # this grace after a release is the same hold, not a new tap;
    # the PTT stop is deferred until tick() sees grace expiry.
    REPEAT_GRACE_S = 0.25

    def __init__(self, session=None, *, mode: str = "toggle",
                 on_start=None, on_stop=None, clock=None,
                 repeat_grace_s: float = REPEAT_GRACE_S):
        if mode not in ("toggle", "ptt"):
            raise ValueError(f"unknown listen mode: {mode!r} "
                             "(expected 'toggle' or 'ptt')")
        self.session = session
        self.mode = mode
        self._on_start = on_start
        self._on_stop = on_stop
        self._active = False
        self._down = False
        self._clock = clock or _time.monotonic
        self._repeat_grace_s = float(repeat_grace_s)
        self._last_release_at: float | None = None
        self._pending_stop = False

    @property
    def active(self) -> bool:
        sess_active = getattr(self.session, "listening_active", None)
        if sess_active is not None:
            return bool(sess_active)
        return self._active

    @property
    def is_down(self) -> bool:
        """True between a fresh press and its matching release."""
        return self._down

    def _start(self) -> None:
        self._active = True
        if self._on_start is not None:
            self._on_start()
        else:
            start = getattr(self.session, "start_listening", None)
            if start is not None:
                start()

    def _stop(self) -> None:
        self._active = False
        if self._on_stop is not None:
            self._on_stop()
        else:
            stop = getattr(self.session, "stop_listening", None)
            if stop is not None:
                stop()

    def on_press(self) -> bool:
        """Handle a key press; returns the new listening state.
        Auto-repeat presses (key already down, or a repeat-pair
        press within the grace after a synthetic release) are
        ignored — they are the same hold, not a new tap."""
        if self._down:
            return self.active
        now = self._clock()
        if (self._last_release_at is not None
                and now - self._last_release_at < self._repeat_grace_s):
            # Auto-repeat pair: cancel any deferred PTT stop and
            # stay in the current state (no toggle flip/start).
            self._down = True
            self._pending_stop = False
            self._last_release_at = None
            return self.active
        self._down = True
        self._last_release_at = None
        self._pending_stop = False
        if self.mode == "ptt":
            if not self.active:
                self._start()
        else:  # toggle
            if self.active:
                self._stop()
            else:
                self._start()
        return self.active

    def on_release(self) -> bool:
        """Handle a key release; returns the listening state.
        Toggle mode: release only clears the down-tracking (and
        arms repeat-grace). PTT: release defers the stop by the
        repeat grace — tick() applies it once grace expires with
        no intervening press, so auto-repeat pairs never flicker.
        A stray release is ignored."""
        was_down = self._down
        self._down = False
        if was_down:
            self._last_release_at = self._clock()
            if self.mode == "ptt":
                self._pending_stop = True
        return self.active

    def tick(self) -> bool:
        """Apply a deferred PTT stop once the repeat grace has
        expired since the release. Called periodically by the
        watcher poll loop. Returns the listening state."""
        if (self._pending_stop
                and self._last_release_at is not None
                and self._clock() - self._last_release_at
                >= self._repeat_grace_s):
            self._pending_stop = False
            self._last_release_at = None
            self._stop()
        return self.active

    def reset(self) -> bool:
        """Clear down-tracking; in PTT mode also stop listening
        (used when the watcher ends while the key is still held,
        so listening can never stick on)."""
        was_down = self._down
        self._down = False
        self._pending_stop = False
        self._last_release_at = None
        if self.mode == "ptt" and (was_down or self.active):
            self._stop()
        return self.active


class GlobalGrabWatcher(threading.Thread):
    """Grabs Escape on the X root window and feeds session.handle_key."""

    def __init__(self, session, keysym=_ESCAPE_KEYSYM,
                 modifiers=_ANY_MODIFIER, on_press=None, on_release=None,
                 grab_mode=_GRAB_MODE_SYNC, state_machine=None):
        super().__init__(daemon=True, name="openskydive-global-grab")
        self.session = session
        self._keysym = keysym
        self._modifiers = modifiers
        self._grab_masks = _grab_masks_for(modifiers)
        # GrabModeSync freezes the keyboard until
        # XAllowEvents(ReplayKeyboard) — safe only because run()
        # replays every press/release BEFORE invoking callbacks
        # (see run()), so the freeze lasts one wakeup, never the
        # duration of user callbacks. GrabModeAsync was prototyped
        # for push-to-talk releases but never delivers the grabbed
        # key's release under Xvfb/XTEST (server key state stuck
        # down until ungrab — passive or active grab, either
        # owner_events value), whereas Sync+replay (the existing
        # Escape/toggle pattern) delivers press and release
        # reliably. start_listen_watcher documents this choice.
        self.grab_mode = grab_mode
        self.state_machine = state_machine
        self.listen_machine = state_machine
        if on_press is not None:
            self._on_press = on_press
        elif keysym == _ESCAPE_KEYSYM:
            self._on_press = lambda: session.handle_key("Escape")
        else:
            self._on_press = lambda: session.toggle()
        self._on_release = on_release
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
        for mask in self._grab_masks:
            x11.XGrabKey(self._dpy, self._esc_keycode, mask, self._root, 0,
                         self.grab_mode, self.grab_mode)
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync(self._dpy, 0)
        self.start()
        return True

    def stop_watching(self) -> None:
        # End a held push-to-talk on watcher teardown so listening
        # can never stick on when the loop that owned the watcher
        # finishes while the user is still holding the key.
        # (Toggle mode's on_release only clears down-tracking.)
        sm = getattr(self, "state_machine", None)
        if sm is not None:
            try:
                sm.reset()  # immediate (no grace) so PTT can't stick
            except Exception:
                pass
        self._halt.set()
        if self.is_alive():
            self.join(timeout=2.0)

    def _poll_ptt_release(self, x11) -> None:
        """PTT release backstop: if the state machine tracks the
        key as down but XQueryKeymap shows its keycode physically
        up, synthesize the release. This does not depend solely on
        the grab delivering the KeyRelease (release delivery
        through passive grabs is exactly what the Async prototype
        found unreliable); polling the physical key state is safe
        — it never freezes or grabs anything, and a duplicate
        delivery is harmless (the state machine ignores stray
        releases)."""
        sm = getattr(self, "state_machine", None)
        if sm is None or getattr(sm, "mode", None) != "ptt":
            return
        if not getattr(sm, "is_down", False):
            return
        try:
            x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            x11.XQueryKeymap.restype = ctypes.c_int
            keys = ctypes.create_string_buffer(32)
            x11.XQueryKeymap(self._dpy, keys)
            code = self._esc_keycode
            down = bool(keys.raw[code >> 3] & (1 << (code & 7)))
        except Exception:
            return
        if not down:
            try:
                sm.on_release()
            except Exception:
                pass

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
                    self._poll_ptt_release(x11)
                    _sm = getattr(self, "state_machine", None)
                    if _sm is not None:
                        try:
                            _sm.tick()  # apply deferred PTT stop
                        except Exception:
                            pass
                    continue
                while x11.XPending(self._dpy) > 0:
                    x11.XNextEvent(self._dpy, buf)
                    etype, keycode = parse_xevent(buf.raw)
                    if self.grab_mode == _GRAB_MODE_SYNC \
                            and etype in (_KEY_PRESS, _KEY_RELEASE):
                        # Sync grab froze the keyboard on this event;
                        # replay it onward FIRST (unfreezing the
                        # device within one wakeup) and only then
                        # run callbacks — a slow callback can never
                        # leave the user's keyboard frozen. (Async
                        # grabs never freeze, so no replay — and no
                        # XAllowEvents that could disturb another
                        # client's grab.)
                        x11.XAllowEvents(self._dpy, _REPLAY_KEYBOARD, 0)
                        x11.XSync(self._dpy, 0)
                    if etype == _KEY_PRESS and keycode == self._esc_keycode:
                        try:
                            self._on_press()
                        except Exception:
                            pass  # a callback must not kill the watcher
                    elif etype == _KEY_RELEASE and keycode == self._esc_keycode:
                        if self._on_release is not None:
                            try:
                                self._on_release()
                            except Exception:
                                pass
        except Exception as exc:  # never take the session down
            self.error = str(exc)
        finally:
            try:
                x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                            ctypes.c_uint, ctypes.c_ulong]
                for mask in self._grab_masks:
                    x11.XUngrabKey(self._dpy, self._esc_keycode, mask,
                                   self._root)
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


def start_listen_watcher(session, mode: str = "toggle") -> GlobalGrabWatcher | None:
    """Ctrl+Space persistent-listening shortcut (X11, best-effort).

    Both modes use the proven Sync grab + replay pattern of the
    Escape/toggle watchers: press -> session.start_listening(),
    press again (toggle) / release (ptt) -> stop_listening().

    Push-to-talk release delivery was prototyped with
    GrabModeAsync first (passive and active grabs, both
    owner_events values, with/without a root event selection):
    under Xvfb/XTEST the grabbed key's KeyRelease never reaches
    the grabbing client and XQueryKeymap stays stuck down until
    ungrab, so async release detection cannot be made safe that
    way. Sync+replay instead delivers press and release reliably
    (each frozen event is replayed before any callback runs, so
    the freeze lasts one watcher wakeup — never a callback's
    duration — and connection teardown releases the grab). As a
    backstop, ``_poll_ptt_release`` additionally synthesizes a
    PTT release from XQueryKeymap, and ending the watcher while
    the key is held synthesizes the release too, so listening can
    never stick on. Coordinator note: live-:0 verification with a
    real keyboard is still worthwhile for PTT timing feel.

    Returns None (watcher lost) when X11 grab is unavailable —
    callers just proceed without the shortcut."""
    machine = ListenToggleStateMachine(session, mode=mode)
    # Sync for both modes: see the docstring (Async release
    # delivery failed every Xvfb prototype; Sync+replay-before-
    # callback is the proven, bounded-freeze pattern here).
    grab_mode = GRAB_MODE_SYNC
    watcher = start_global_watcher(
        session, keysym=LISTEN_KEYSYM, modifiers=LISTEN_MODIFIERS,
        on_press=machine.on_press, on_release=machine.on_release,
        grab_mode=grab_mode, state_machine=machine)
    if watcher is not None:
        watcher.listen_machine = machine
    return watcher
