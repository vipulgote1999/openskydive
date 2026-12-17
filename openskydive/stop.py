"""Stop controls, user-takeover arbitration and input-release bookkeeping.

Pure helpers distilled from the Linux Freefall client analysis
(``docs/GHIDRA-FREEFALL.md`` findings #9/#11/#17):

- agent-tagged synthetic input (``EVENT_TAG``) is never mistaken for the
  user stopping or steering the agent;
- Esc twice within a configurable window stops everything
  (``KillSwitch`` / ``EscEscDetector``; OpenSkydive keeps its 0.8 s
  default, Freefall's 1.0 s is available via the ``window`` argument);
- a dead/EOF stop-monitor channel turns into a stop signal, while an
  idle or merely quiet (still open) monitor never does;
- held keys/buttons are tracked and released idempotently through
  ``HeldInput.let_go()``;
- GlobalShortcuts portal validation rejects empty/compositor-unbound
  triggers and only accepts matching ``Activated`` signals.

Everything here is stdlib-only and usable without X11/Wayland/D-Bus so
it can be unit tested headlessly; the OS backends in ``keywatch.py``,
``globalkey.py``, ``input_backends.py``, ``wlvirtual.py`` and
``wlpointer.py`` call into these helpers.
"""
from __future__ import annotations

import enum
import inspect
import logging
import math
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import logging_utils as _logging_utils

_LOG_TEXT_LIMIT = 300


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_text(value: Any, limit: int = _LOG_TEXT_LIMIT) -> str:
    try:
        return _logging_utils.redact(str(value))[:limit]
    except Exception:
        return "<unprintable>"


def _tag_value(tag: Any):
    if isinstance(tag, bool):
        return int(tag)
    if isinstance(tag, (int,)):
        return int(tag)
    try:
        return int(tag)
    except Exception:
        return _safe_text(tag, 80)


def _log_stop(event: str, data: dict | None = None, *,
              level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "stop", event, data or {}, level=level, component="stop")
    except Exception:
        pass


def _log_input(event: str, data: dict | None = None, *,
               level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "input", event, data or {}, level=level, component="stop")
    except Exception:
        pass


def _warn(message: str) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.get_logger("stop").warning(_safe_text(message))
    except Exception:
        pass

# Tag put on every input event the agent synthesises so monitors can tell
# agent input from the human's (same value as Freefall's safety.rs).

_AGENT_ESCAPE_LOCK = threading.Lock()
_agent_escape_count = 0
_agent_escape_until = 0.0
AGENT_ESCAPE_ECHO_GRACE_S = 0.65


def note_agent_escape_presses(count: int = 1, *, grace_s: float | None = None,
                              now: float | None = None) -> None:
    """Record Escape presses the agent is injecting via xdotool/XTEST.

    XGrabKey on the root window sees XTEST-injected Escape as an ordinary
    key press (there is no XSendEvent flag), so an agent pressing Escape
    would trip the user's double-Escape kill switch or stop.  The input
    backend notes its own presses just before injecting; the global
    watcher consumes that many matching echoes within a short grace.
    """
    global _agent_escape_count, _agent_escape_until
    n = max(0, int(count))
    if n <= 0:
        return
    t = time.monotonic() if now is None else float(now)
    grace = (AGENT_ESCAPE_ECHO_GRACE_S if grace_s is None
             else max(0.0, float(grace_s)))
    with _AGENT_ESCAPE_LOCK:
        if t > _agent_escape_until:
            _agent_escape_count = 0
        _agent_escape_count += n
        _agent_escape_until = max(_agent_escape_until, t + grace)


def consume_agent_escape_echo(*, now: float | None = None) -> bool:
    """True when an incoming Escape matches a pending agent-injected one."""
    global _agent_escape_count
    t = time.monotonic() if now is None else float(now)
    with _AGENT_ESCAPE_LOCK:
        if _agent_escape_count <= 0 or t > _agent_escape_until:
            _agent_escape_count = 0
            return False
        _agent_escape_count -= 1
        return True


def reset_agent_escape_echoes() -> None:
    global _agent_escape_count, _agent_escape_until
    with _AGENT_ESCAPE_LOCK:
        _agent_escape_count = 0
        _agent_escape_until = 0.0

EVENT_TAG = 0x05C7D1FE

# Reason recorded when the double-Escape kill switch trips.
STOP_REASON = "Esc pressed twice"
REASON = STOP_REASON

# OpenSkydive's historical detector window; Freefall uses 1.0 s.  Both are
# configurable on every detector/arbiter below.
ESC_WINDOW_S = 0.8
FREEFALL_WINDOW_S = 1.0

# GlobalShortcuts portal constants for the stop shortcut.
STOP_SHORTCUT_ID = "openskydive-stop"
STOP_SHORTCUT_DESCRIPTION = "Stop OpenSkydive (everything it is doing)"
STOP_SHORTCUT_TRIGGER = "LOGO+Escape"


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def valid_timestamp(value: Any) -> bool:
    """Finite, non-negative timestamp (reject NaN/inf/bool/negative)."""
    return _is_finite_number(value) and float(value) >= 0.0


def _validate_window(window: Any) -> float:
    if not _is_finite_number(window):
        raise ValueError(f"window must be a finite number, got {window!r}")
    w = float(window)
    if w < 0.0:
        raise ValueError(f"window must be >= 0, got {window!r}")
    return w


def is_escape_key(key: Any) -> bool:
    return isinstance(key, str) and key.strip().lower() in ("escape", "esc")


def normalize_kind(kind: Any) -> str:
    """Normalize event-kind spellings (KeyDown/key-down/KEY_DOWN)."""
    if isinstance(kind, enum.Enum):
        kind = kind.value
    text = str(kind or "").strip().lower()
    return text.replace("-", "_").replace(" ", "_")


_KEY_DOWN_KINDS = frozenset({
    "key_down", "keydown", "key_press", "keypress", "press",
})
_KEY_UP_KINDS = frozenset({
    "key_up", "keyup", "key_release", "keyrelease", "release",
})
_MOUSE_DOWN_KINDS = frozenset({
    "mouse_down", "mousedown", "button_down", "buttondown", "click",
})
_MOUSE_UP_KINDS = frozenset({
    "mouse_up", "mouseup", "button_up", "buttonup",
})
_MOUSE_MOVE_KINDS = frozenset({
    "mouse_move", "mousemove", "motion", "pointer_move",
})
_SCROLL_KINDS = frozenset({
    "scroll", "wheel", "axis",
})
_MONITOR_DEAD_KINDS = frozenset({
    "monitor_dead", "monitor_eof", "monitor_died", "channel_dead",
    "channel_eof", "eof", "disconnected", "dead",
})


@dataclass
class UserEvent:
    """One user/input event observed by a stop monitor.

    ``tag`` carries the originating device/event tag; ``EVENT_TAG`` marks
    synthetic events posted by the agent itself.  ``timestamp`` is a
    monotonic-seconds float.
    """

    kind: str
    key: str = ""
    timestamp: float = 0.0
    source: str = ""
    tag: int = 0

    @property
    def t(self) -> float:
        """Freefall-style alias for ``timestamp``."""
        return self.timestamp


def is_agent_tagged(event: Any) -> bool:
    """True when *event* carries the agent's synthetic-input tag."""
    if event is None:
        return False
    if isinstance(event, bool):
        return False
    if isinstance(event, int):
        return event == EVENT_TAG
    tag = getattr(event, "tag", None)
    if tag is None and isinstance(event, dict):
        tag = event.get("tag")
    if tag is None or isinstance(tag, bool):
        return False
    try:
        return int(tag) == EVENT_TAG
    except (TypeError, ValueError):
        return False


class KillSwitch:
    """Latched Esc-twice detector.

    Out-of-order (stale) timestamps are ignored instead of poisoning the
    last-press slot.  Two events at the same valid timestamp count as a
    double press (this is how a portal/stop-monitor shortcut delivers
    ``stop_events``).  Negative, NaN and infinite timestamps are ignored
    safely.
    """

    def __init__(self, window_s: float = ESC_WINDOW_S, clock=None):
        self.window_s = _validate_window(window_s)
        self.reason: str | None = None
        self.source: str = ""
        self._last: float | None = None
        self._clock = clock or time.monotonic

    @property
    def stopped(self) -> bool:
        return self.reason is not None

    @property
    def last_timestamp(self) -> float | None:
        return self._last

    def trigger(self, why: str = STOP_REASON, *, source: str = "") -> str:
        """Latch the first stop reason (later triggers do not overwrite)."""
        if self.reason is None:
            self.reason = str(why) if why else STOP_REASON
            self.source = str(source or "")
            _log_stop(
                "kill_switch_trigger",
                {"reason": _safe_text(self.reason), "source": self.source},
                level=logging.INFO,
            )
        return self.reason

    def on_escape(self, t: float | None = None, *, source: str = "") -> bool:
        """Feed one Escape press; True when it completes an Esc-twice."""
        if t is None:
            t = self._clock()
        if not valid_timestamp(t):
            return False
        t = float(t)
        if self._last is not None:
            dt = t - self._last
            if dt < 0.0:
                # Stale/out-of-order event: ignore it, keep the newer press.
                return False
            if dt <= self.window_s:
                self._last = None
                self.trigger(STOP_REASON, source=source)
                return True
        self._last = t
        return False

    def feed(self, key: Any, now: float | None = None, *,
             source: str = "", tag: Any = 0) -> bool:
        """Key-oriented facade: non-Escape keys reset the detector."""
        if is_agent_tagged(tag if not isinstance(tag, UserEvent) else tag):
            _log_stop(
                "agent_tag_ignored",
                {"handler": "KillSwitch", "tag": _tag_value(tag)},
                level=logging.DEBUG,
            )
            return False
        if isinstance(key, UserEvent):
            if is_agent_tagged(key):
                return False
            now = key.timestamp if now is None else now
            source = key.source or source
            key = key.key
        if not is_escape_key(key):
            self._last = None
            return False
        return self.on_escape(now, source=source)

    def reset(self) -> None:
        self.reason = None
        self.source = ""
        self._last = None


class EscEscDetector:
    """Double-Escape stop detector (configurable window).

    Keeps OpenSkydive's 0.8 s default and accepts Freefall's 1.0 s (or any
    non-negative finite value).  Non-Escape keys reset the detector, matching
    the existing session-side detector.  Agent-tagged synthetic events are
    ignored without disturbing state.  Invalid/negative/out-of-order
    timestamps are ignored safely.
    """

    def __init__(self, window: float = ESC_WINDOW_S, clock=None):
        if not _is_finite_number(window):
            raise ValueError(f"window must be a finite number, got {window!r}")
        self.window = float(window)
        if self.window < 0.0:
            raise ValueError(f"window must be >= 0, got {window!r}")
        self._window_s = _validate_window(window)
        self._clock = clock or time.monotonic
        self._last: float | None = None
        self.last_source: str = ""

    @property
    def window_s(self) -> float:
        return self.window

    @property
    def last_timestamp(self) -> float | None:
        return self._last

    def reset(self) -> None:
        self._last = None
        self.last_source = ""

    def feed(self, key: Any = "Escape", now: float | None = None, *,
             source: str = "", tag: Any = 0) -> bool:
        if isinstance(key, UserEvent):
            event = key
            if is_agent_tagged(event):
                _log_stop(
                    "agent_tag_ignored",
                    {"handler": "EscEscDetector", "tag": _tag_value(event.tag),
                     "key": str(getattr(event, "key", ""))[:80]},
                    level=logging.DEBUG,
                )
                return False
            if now is None:
                now = event.timestamp
            source = event.source or source
            tag = event.tag
            key = event.key
        if is_agent_tagged(tag):
            _log_stop(
                "agent_tag_ignored",
                {"handler": "EscEscDetector", "tag": _tag_value(tag),
                 "key": str(key)[:80]},
                level=logging.DEBUG,
            )
            return False
        if not is_escape_key(key):
            self._last = None
            return False
        t = self._clock() if now is None else now
        if not valid_timestamp(t):
            return False
        t = float(t)
        if self._last is not None:
            dt = t - self._last
            if dt < 0.0:
                return False
            if dt <= self._window_s:
                self._last = None
                self.last_source = str(source or "")
                _log_stop(
                    "esc_esc_stop",
                    {
                        "reason": STOP_REASON,
                        "source": self.last_source,
                        "tag": _tag_value(tag),
                        "key": str(key)[:80],
                        "window_s": self.window,
                    },
                    level=logging.INFO,
                )
                return True
        self._last = t
        self.last_source = str(source or "")
        return False

    observe = feed


class Decision(str, enum.Enum):
    """What the input arbiter wants done with an observed event."""

    IGNORE = "ignore"
    INTERRUPT = "interrupt"
    KILL_ALL = "kill_all"

    # CamelCase aliases matching Freefall's enum names.
    Ignore = "ignore"
    Interrupt = "interrupt"
    KillAll = "kill_all"

    def __str__(self) -> str:  # stable string form ("kill_all")
        return self.value


class InputArbiter:
    """Pure user-input arbiter (Freefall KillSwitch/InputArbiter rules).

    - Events tagged ``EVENT_TAG`` are always ``Ignored`` (agent synthetic).
    - Esc twice within the window => ``KillAll`` (stop everything).
    - A single Esc while the agent is busy => ``Interrupt`` (takeover);
      while idle => ``Ignore``.
    - Other key/button presses and scrolls while busy => ``Interrupt``.
    - Three mouse moves within 0.25 s while busy => ``Interrupt``.
    - Releases while busy => ``Ignore``.
    - Explicit monitor-death events => ``KillAll``.
    """

    MOVE_WINDOW_S = 0.25
    MOVE_COUNT = 3

    def __init__(self, window_s: float = ESC_WINDOW_S, clock=None, *,
                 move_window_s: float = MOVE_WINDOW_S,
                 move_count: int = MOVE_COUNT):
        self.window_s = _validate_window(window_s)
        self._clock = clock or time.monotonic
        self.kill = KillSwitch(window_s=self.window_s, clock=self._clock)
        self.moves: list[float] = []
        self._move_window_s = _validate_window(move_window_s)
        self._move_count = max(1, int(move_count))

    @property
    def stopped(self) -> bool:
        return self.kill.stopped

    @property
    def reason(self) -> str | None:
        return self.kill.reason

    @property
    def source(self) -> str:
        return self.kill.source

    @property
    def esc(self) -> KillSwitch:
        return self.kill

    def reset(self) -> None:
        self.kill.reset()
        self.moves.clear()

    def observe(self, event: UserEvent, agent_busy: bool = False) -> Decision:
        if event is None:
            return Decision.IGNORE
        if is_agent_tagged(event):
            _log_stop(
                "agent_tag_ignored",
                {
                    "handler": "InputArbiter",
                    "tag": _tag_value(getattr(event, "tag", 0)),
                    "kind": normalize_kind(getattr(event, "kind", ""))[:40],
                    "source": _safe_text(getattr(event, "source", "") or "", 80),
                },
                level=logging.DEBUG,
            )
            return Decision.IGNORE
        kind = normalize_kind(getattr(event, "kind", ""))
        key = getattr(event, "key", "")
        ts = getattr(event, "timestamp", 0.0)
        source = getattr(event, "source", "") or ""

        if kind in _MONITOR_DEAD_KINDS:
            self.kill.trigger("stop monitor died", source=source)
            _log_stop(
                "arbiter_decision",
                {"decision": str(Decision.KILL_ALL), "kind": kind[:40],
                 "source": _safe_text(source, 80), "agent_busy": bool(agent_busy),
                 "reason": "monitor_dead"},
                level=logging.INFO,
            )
            return Decision.KILL_ALL

        if kind in _KEY_DOWN_KINDS:
            if is_escape_key(key):
                if not valid_timestamp(ts):
                    return Decision.IGNORE
                if self.kill.on_escape(ts, source=source):
                    _log_stop(
                        "arbiter_decision",
                        {"decision": str(Decision.KILL_ALL), "kind": kind[:40],
                         "key": str(key)[:40],
                         "source": _safe_text(source, 80),
                         "agent_busy": bool(agent_busy),
                         "reason": STOP_REASON},
                        level=logging.INFO,
                    )
                    return Decision.KILL_ALL
                decision = (Decision.INTERRUPT if agent_busy
                            else Decision.IGNORE)
                if decision is not Decision.IGNORE:
                    _log_stop(
                        "arbiter_decision",
                        {"decision": str(decision), "kind": kind[:40],
                         "key": str(key)[:40],
                         "source": _safe_text(source, 80),
                         "agent_busy": bool(agent_busy)},
                        level=logging.DEBUG,
                    )
                return decision
            if not agent_busy:
                return Decision.IGNORE
            _log_stop(
                "arbiter_decision",
                {"decision": str(Decision.INTERRUPT), "kind": kind[:40],
                 "key": str(key)[:40],
                 "source": _safe_text(source, 80),
                 "agent_busy": bool(agent_busy)},
                level=logging.DEBUG,
            )
            return Decision.INTERRUPT

        if kind in _MOUSE_DOWN_KINDS or kind in _SCROLL_KINDS:
            decision = Decision.INTERRUPT if agent_busy else Decision.IGNORE
            if decision is not Decision.IGNORE:
                _log_stop(
                    "arbiter_decision",
                    {"decision": str(decision), "kind": kind[:40],
                     "source": _safe_text(source, 80),
                     "agent_busy": bool(agent_busy)},
                    level=logging.DEBUG,
                )
            return decision

        if kind in _MOUSE_MOVE_KINDS:
            if not agent_busy or not valid_timestamp(ts):
                return Decision.IGNORE
            ts = float(ts)
            self.moves = [t for t in self.moves
                          if 0.0 <= ts - t <= self._move_window_s]
            self.moves.append(ts)
            if len(self.moves) >= self._move_count:
                _log_stop(
                    "arbiter_decision",
                    {"decision": str(Decision.INTERRUPT), "kind": kind[:40],
                     "source": _safe_text(source, 80),
                     "agent_busy": bool(agent_busy),
                     "reason": "mouse_moves"},
                    level=logging.DEBUG,
                )
                return Decision.INTERRUPT
            return Decision.IGNORE

        # KeyUp / MouseUp and unknown kinds never trigger takeover/stop.
        return Decision.IGNORE


def stop_events(t: float) -> list[UserEvent]:
    """Two Escape presses at the same timestamp (portal/shortcut stop)."""
    ts = float(t) if valid_timestamp(t) else 0.0
    return [
        UserEvent(kind="key_down", key="Escape", timestamp=ts,
                  source="monitor", tag=0),
        UserEvent(kind="key_down", key="Escape", timestamp=ts,
                  source="monitor", tag=0),
    ]


class HeldInput:
    """Tracks held mouse buttons and keys and releases them idempotently.

    Callbacks may be supplied per held item (or as a default).  They are
    invoked with ``(kind, name)``, ``(name)`` or ``()`` depending on their
    signature.  Callback failures never stop the remaining releases; they
    are recorded in ``last_errors``.
    """

    def __init__(self, release: Callable | None = None):
        self._default = release
        # Ordered mapping (kind, name) -> callback | None
        self._items: dict[tuple[str, Any], Callable | None] = {}
        self.last_errors: list[Exception] = []

    @property
    def keys(self) -> list[Any]:
        return [name for (kind, name) in self._items if kind == "key"]

    @property
    def buttons(self) -> list[Any]:
        return [name for (kind, name) in self._items if kind == "button"]

    @property
    def held(self) -> list[tuple[str, Any]]:
        return list(self._items.keys())

    def is_empty(self) -> bool:
        return not self._items

    def hold(self, kind: str, name: Any,
             release: Callable | None = None) -> None:
        key = (str(kind), name)
        if key in self._items:
            if release is not None:
                self._items[key] = release
            return
        self._items[key] = release if release is not None else self._default

    def hold_key(self, key: str, release: Callable | None = None) -> None:
        self.hold("key", key, release)

    def hold_button(self, button: Any, release: Callable | None = None) -> None:
        self.hold("button", button, release)

    # Aliases used by callers/backends.
    key_down = hold_key
    button_down = hold_button
    mouse_down = hold_button
    track_key = hold_key
    track_button = hold_button

    @staticmethod
    def _invoke(callback: Callable, kind: str, name: Any) -> None:
        try:
            sig = inspect.signature(callback)
        except (TypeError, ValueError):
            callback(kind, name)
            return
        for args in ((kind, name), (name,), ()):
            try:
                sig.bind(*args)
            except TypeError:
                continue
            callback(*args)
            return
        callback()

    def release(self, kind: str, name: Any) -> bool:
        return self._release_if_held(str(kind), name)

    def _release_if_held(self, kind: str, name: Any) -> bool:
        key = (str(kind), name)
        if key not in self._items:
            return False
        callback = self._items.pop(key)
        if callback is not None:
            try:
                self._invoke(callback, str(kind), name)
            except Exception as exc:
                self.last_errors.append(exc)
                _log_input(
                    "held_release_failed",
                    {"kind": str(kind), "name": _safe_text(name, 80),
                     "error": _safe_text(exc)},
                    level=logging.WARNING,
                )
                _warn(f"held input release failed for {kind} {name!r}: {exc}")
        return True

    def release_key(self, key: str) -> bool:
        return self._release_if_held("key", key)

    def release_button(self, button: Any) -> bool:
        return self._release_if_held("button", button)

    key_up = release_key
    button_up = release_button
    mouse_up = release_button

    def let_go(self) -> list[tuple[str, Any]]:
        """Release everything held, once; later calls return ``[]``."""
        items = list(self._items.items())
        self._items.clear()
        self.last_errors = []
        released: list[tuple[str, Any]] = []
        for (kind, name), callback in reversed(items):
            released.append((kind, name))
            if callback is None:
                continue
            try:
                self._invoke(callback, kind, name)
            except Exception as exc:
                self.last_errors.append(exc)
                _log_input(
                    "held_release_failed",
                    {"kind": str(kind), "name": _safe_text(name, 80),
                     "error": _safe_text(exc)},
                    level=logging.WARNING,
                )
                _warn(f"held input release failed for {kind} {name!r}: {exc}")
        if released or self.last_errors:
            _log_input(
                "held_release",
                {
                    "released": len(released),
                    "keys": [str(name)[:80] for kind, name in released
                             if kind == "key"],
                    "buttons": [str(name)[:80] for kind, name in released
                                if kind == "button"],
                    "errors": len(self.last_errors),
                },
                level=logging.INFO,
            )
        return released

    release_all = let_go


class Signal(str, enum.Enum):
    """Signals carried over a stop-monitor channel."""

    USER = "user"
    STOP = "stop"
    EOF = "eof"

    User = "user"
    Stop = "stop"

    def __str__(self) -> str:
        return self.value


STOP = Signal.STOP
EOF = object()


class _QueueChannel:
    """Tiny sender/receiver pair with explicit close (EOF) semantics."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def send(self, item: Any) -> bool:
        if self._closed:
            return False
        self._q.put(item)
        return True

    put = send

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._q.put(EOF)

    def get_nowait(self) -> Any:
        item = self._q.get_nowait()
        if item is EOF:
            raise EOFError("stop-monitor channel closed")
        return item


class ChannelMonitor:
    """Drains monitor events; a dead/EOF channel becomes a stop signal.

    An idle monitor (no OS side) and a quiet/live monitor (channel open but
    nothing sent) never report a stop.  A channel that disconnects/EOFs is
    reported once as two same-timestamp Escape events (``stop_events``).
    """

    def __init__(self, channel: Any = None, *, idle: bool = False,
                 clock=None):
        self._idle = bool(idle)
        self._clock = clock or time.monotonic
        self._channel = channel if channel is not None else _QueueChannel()
        self._dead = False
        self._dead_reported = False
        self.last_error: str | None = None
        self.dead = False
        _log_stop(
            "monitor_created",
            {"idle": self._idle},
            level=logging.DEBUG,
        )

    @classmethod
    def idle(cls, clock=None) -> "ChannelMonitor":
        """Monitor with no OS side: always quiet, never reports a stop."""
        return cls(idle=True, clock=clock)

    @classmethod
    def new(cls, clock=None) -> tuple["ChannelMonitor", _QueueChannel]:
        channel = _QueueChannel()
        return cls(channel, clock=clock), channel

    @classmethod
    def create(cls, clock=None) -> tuple["ChannelMonitor", _QueueChannel]:
        return cls.new(clock=clock)

    @property
    def channel(self) -> Any:
        return self._channel

    @property
    def sender(self) -> Any:
        return self._channel

    def send(self, item: Any) -> bool:
        if self._idle:
            return False
        send = getattr(self._channel, "send", None) or getattr(
            self._channel, "put", None)
        if send is None:
            return False
        try:
            send(item)
            return True
        except Exception:
            return False

    def close_channel(self) -> None:
        if self._idle:
            return
        close = getattr(self._channel, "close", None)
        if callable(close):
            try:
                close()
                _log_stop(
                    "monitor_closed",
                    {"idle": False},
                    level=logging.DEBUG,
                )
            except Exception as exc:
                _log_stop(
                    "monitor_close_error",
                    {"error": _safe_text(exc)},
                    level=logging.WARNING,
                )

    def _now(self) -> float:
        try:
            now = float(self._clock())
        except Exception:
            return 0.0
        return now if valid_timestamp(now) else 0.0

    def _channel_closed(self) -> bool:
        ch = self._channel
        closed = getattr(ch, "closed", False)
        if callable(closed):
            try:
                closed = closed()
            except Exception:
                closed = False
        if closed:
            return True
        alive = getattr(ch, "is_alive", None)
        if callable(alive):
            try:
                return not bool(alive())
            except Exception:
                return False
        return False

    def _report_dead(self, out: list[UserEvent],
                     error: str = "stop-monitor channel disconnected") -> None:
        if self._idle:
            return
        self.dead = True
        if error and self.last_error is None:
            self.last_error = error
        if self._dead_reported:
            return
        self._dead_reported = True
        _log_stop(
            "monitor_dead",
            {"error": _safe_text(error or "stop-monitor channel disconnected"),
             "last_error": _safe_text(self.last_error or "")},
            level=logging.WARNING,
        )
        out.extend(stop_events(self._now()))

    def drain(self) -> list[UserEvent]:
        if self._idle:
            return []
        out: list[UserEvent] = []
        getter = getattr(self._channel, "get_nowait", None)
        if not callable(getter):
            getter = getattr(self._channel, "get", None)
            if not callable(getter):
                return out
            def get_nowait():
                return getter(False)
        else:
            get_nowait = getter
        while True:
            try:
                item = get_nowait()
            except queue.Empty:
                if self._channel_closed():
                    self._report_dead(out)
                break
            except EOFError as exc:
                self._report_dead(out, str(exc) or "stop-monitor channel closed")
                break
            except (BrokenPipeError, ConnectionError, OSError) as exc:
                self._report_dead(out, f"stop-monitor channel error: {exc}")
                break
            if item is None or item is EOF or item is Signal.EOF or item == Signal.EOF:
                self._report_dead(out)
                break
            if item is STOP or item is Signal.STOP or item == Signal.STOP:
                _log_stop(
                    "stop_signal",
                    {"signal": "stop"},
                    level=logging.INFO,
                )
                out.extend(stop_events(self._now()))
                continue
            if isinstance(item, UserEvent):
                out.append(item)
        return out

    drain_events = drain
    poll = drain


def _shortcut_entry(entry: Any) -> tuple[Any, Any]:
    """Extract (id, trigger) from pairs, dicts or GlobalShortcut objects."""
    if isinstance(entry, dict):
        return (entry.get("id", entry.get("shortcut_id")),
                entry.get("trigger", entry.get("preferred_trigger")))
    if isinstance(entry, GlobalShortcut):
        return entry.id, entry.trigger
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return entry[0], entry[1]
    if hasattr(entry, "id") and hasattr(entry, "trigger"):
        return getattr(entry, "id"), getattr(entry, "trigger")
    raise ValueError(f"invalid bound shortcut entry: {entry!r}")


def bound_trigger(shortcuts: Iterable[Any],
                  shortcut_id: str = STOP_SHORTCUT_ID) -> str:
    """Return the non-empty trigger bound to *shortcut_id*, else raise.

    Mirrors Freefall's ``bound_trigger``: a shortcut the compositor never
    confirmed, or one with an empty trigger, cannot stop the agent.
    """
    if shortcuts is None:
        raise ValueError("the compositor bound no keys to the stop shortcut")
    for entry in shortcuts:
        try:
            sid, trigger = _shortcut_entry(entry)
        except ValueError:
            continue
        if sid == shortcut_id and isinstance(trigger, str) and trigger.strip():
            return trigger.strip()
    raise ValueError("the compositor bound no keys to the stop shortcut")


class GlobalShortcut:
    """Validated GlobalShortcuts portal stop shortcut description."""

    def __init__(self, id: str = STOP_SHORTCUT_ID,
                 description: str = STOP_SHORTCUT_DESCRIPTION,
                 trigger: str = STOP_SHORTCUT_TRIGGER,
                 preferred_trigger: str | None = None,
                 signal: str = "Activated"):
        self.id = id
        self.description = description
        self.trigger = trigger if preferred_trigger is None else preferred_trigger
        self.signal = signal

    @property
    def preferred_trigger(self) -> str:
        return self.trigger

    @property
    def shortcut_id(self) -> str:
        return self.id

    def validate(self) -> "GlobalShortcut":
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("stop shortcut id must be non-empty")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("stop shortcut description must be non-empty")
        if not isinstance(self.trigger, str) or not self.trigger.strip():
            raise ValueError(
                "the compositor bound no keys to the stop shortcut")
        if self.signal != "Activated":
            raise ValueError("stop shortcut signal must be 'Activated'")
        return self

    def binding_request(self) -> dict:
        self.validate()
        return {
            "id": self.id,
            "description": self.description,
            "preferred_trigger": self.trigger,
        }

    def matches_activation(self, signal_name: str = "Activated",
                           shortcut_id: str | None = None) -> bool:
        if signal_name != "Activated":
            return False
        if shortcut_id is not None and shortcut_id != self.id:
            return False
        return True

    def is_activated(self, shortcut_id: str, signal_name: str = "Activated",
                     trigger: str | None = None) -> bool:
        if not self.matches_activation(signal_name, shortcut_id):
            return False
        if trigger is not None and (not isinstance(trigger, str)
                                    or not trigger.strip()):
            return False
        return True

    def __repr__(self) -> str:
        return (f"GlobalShortcut(id={self.id!r}, "
                f"description={self.description!r}, trigger={self.trigger!r})")


def shortcut_activated(shortcut_id: Any, signal_name: str = "Activated", *,
                       expected_id: str = STOP_SHORTCUT_ID,
                       trigger: str | None = None) -> Signal | None:
    """Map a portal shortcut signal to ``Signal.STOP`` or ``None``.

    Only the matching shortcut id and the ``Activated`` signal count; a
    provided but empty trigger/unconfirmed binding is refused.
    """
    if signal_name != "Activated":
        return None
    if shortcut_id != expected_id:
        return None
    if trigger is not None and (not isinstance(trigger, str)
                                or not trigger.strip()):
        return None
    return Signal.STOP


def _accepts_kwarg(handler: Callable, name: str) -> bool:
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY):
            return True
    return False


def deliver_handle_key(session: Any, key: str, *, source: str = "",
                       tag: Any = 0) -> bool:
    """Invoke ``session.handle_key`` with optional source/tag kwargs.

    Backward compatible with legacy ``handle_key(key)`` handlers (existing
    tests and third-party stubs).  Agent-tagged events are ignored before
    delivery.
    """
    if is_agent_tagged(tag):
        _log_stop(
            "agent_tag_ignored",
            {"handler": "deliver_handle_key", "tag": _tag_value(tag),
             "key": str(key)[:80], "source": _safe_text(source, 80)},
            level=logging.DEBUG,
        )
        return False
    handler = getattr(session, "handle_key", None)
    if not callable(handler):
        return False
    kwargs = {}
    if _accepts_kwarg(handler, "source"):
        kwargs["source"] = str(source or "")
    if _accepts_kwarg(handler, "tag"):
        kwargs["tag"] = tag
    if kwargs:
        try:
            return bool(handler(key, **kwargs))
        except TypeError:
            # inspect may have seen an opaque callable; fall back cleanly.
            pass
    return bool(handler(key))


def record_stop(session: Any, *, reason: str = STOP_REASON,
                source: str = "") -> None:
    """Best-effort attach reason/source to a session for status reporting."""
    if session is None:
        return
    for name in ("stop_reason", "last_stop_reason"):
        try:
            setattr(session, name, reason)
        except Exception:
            pass
    for name in ("stop_source", "last_stop_source"):
        try:
            setattr(session, name, source)
        except Exception:
            pass


def call_session_stop(session: Any) -> bool:
    stop = getattr(session, "stop", None)
    if not callable(stop):
        return False
    try:
        stop()
        return True
    except Exception:
        return False
