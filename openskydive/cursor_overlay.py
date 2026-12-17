"""Stateful, system-wide cursor overlay (Freefall-style companion cursor).

Standalone module: pure state machine + headless renderer + optional
X11/Tk overlay.  Stdlib-only at runtime.

Visual/flight constants and the state vocabulary are ported from the
MIT-licensed Freefall project (Copyright (c) 2026 Freefall contributors;
https://github.com/walidboulanouar/freefall), reimplemented for
OpenSkydive's stdlib-only X11 stack.  No Freefall assets are copied.

Platform notes:
- X11 (``DISPLAY``): borderless override-redirect topmost Tk window that
  follows the pointer at ~30 fps.  Click-through is enforced with the X11
  Shape extension (empty ``ShapeInput`` region).  If click-through cannot
  be installed the overlay refuses to show itself and the factory falls
  back to headless, so it can never block desktop clicks.
- Wayland (``WAYLAND_DISPLAY``): a process cannot position a global
  overlay; auto-selection degrades to the headless renderer (state events
  are still recorded for in-app/Web UI consumption).
- Headless / tests / ``--no-cursor-overlay`` / env disable: headless
  renderer records frames only.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

try:  # pragma: no cover - import always succeeds in package context
    from .frames import BackendUnavailable
except Exception:  # pragma: no cover
    class BackendUnavailable(RuntimeError):
        pass

try:
    from .redact import redact as _redact
except Exception:  # pragma: no cover
    def _redact(text: str, extra=()) -> str:
        return str(text)


# ---------------------------------------------------------------------------
# States, palette, pure helpers
# ---------------------------------------------------------------------------

class CursorState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    PAUSED = "paused"
    ERROR = "error"
    DONE = "done"

    # Freefall's protocol has a "waiting" label; treated as paused.
    WAITING = "paused"

    def __str__(self) -> str:  # nice in logs/tests
        return self.value


# Palette sampled from Freefall Theme.Palette (canopy/hold/cutaway/landed)
# and adapted to the requested state colors.
STATE_STYLES: dict[CursorState, dict[str, str]] = {
    CursorState.IDLE: {
        "color": "#FF6233", "hi": "#FF8F61", "deep": "#E34A1C",
        "icon": "drop", "label": "Idle",
    },
    CursorState.LISTENING: {
        "color": "#FF8F61", "hi": "#FFC08F", "deep": "#FF6233",
        "icon": "mic", "label": "Listening",
    },
    CursorState.THINKING: {
        "color": "#F25A3C", "hi": "#FF8A6B", "deep": "#D63F22",
        "icon": "dots", "label": "Thinking",
    },
    CursorState.WORKING: {
        "color": "#E34A1C", "hi": "#FF7A4D", "deep": "#C23A13",
        "icon": "target", "label": "Working",
    },
    CursorState.PAUSED: {
        "color": "#F2A600", "hi": "#FFC44D", "deep": "#D48A00",
        "icon": "pause", "label": "Paused",
    },
    CursorState.ERROR: {
        "color": "#E3365A", "hi": "#FF5577", "deep": "#B82443",
        "icon": "alert", "label": "Error",
    },
    CursorState.DONE: {
        "color": "#1FA971", "hi": "#38C98B", "deep": "#15845A",
        "icon": "check", "label": "Done",
    },
}

# Deterministic display precedence (highest first).
STATE_PRECEDENCE: tuple[CursorState, ...] = (
    CursorState.PAUSED,
    CursorState.ERROR,
    CursorState.LISTENING,
    CursorState.THINKING,
    CursorState.WORKING,
    CursorState.DONE,
    CursorState.IDLE,
)

MAX_MESSAGE_LEN = 48
ERROR_SHAKE_S = 0.6
DONE_TIMEOUT_S = 1.8
ERROR_TIMEOUT_S = 2.0
WORKING_TIMEOUT_S = 4.0
DEFAULT_FPS = 30

_HOTSPOT = (16.0, 16.0)  # cursor tip inside the overlay window


def palette_for(state: CursorState) -> tuple[str, str, str]:
    s = STATE_STYLES[_coerce_state(state)]
    return (s["color"], s["hi"], s["deep"])


def icon_for(state: CursorState) -> str:
    return STATE_STYLES[_coerce_state(state)]["icon"]


def _coerce_state(state) -> CursorState:
    if isinstance(state, CursorState):
        return state
    s = str(state or "idle").strip().lower().replace("_", "-")
    aliases = {
        "waiting": "paused", "waiting-for-you": "paused", "hold": "paused",
        "listen": "listening", "paused-by-user": "paused",
        "stopped": "paused", "stop": "paused",
        "complete": "done", "completed": "done", "finished": "done",
        "success": "done", "err": "error", "fail": "error",
    }
    s = aliases.get(s, s)
    try:
        return CursorState(s)
    except ValueError:
        return CursorState.IDLE


def sanitize_message(text, limit: int = MAX_MESSAGE_LEN) -> str:
    """Redact secrets, strip control chars, collapse whitespace, truncate."""
    try:
        s = "" if text is None else str(text)
    except Exception:
        s = ""
    try:
        s = _redact(s)
    except Exception:
        pass
    # Drop control characters (including newlines/tabs) to one space.
    s = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[: max(1, limit - 1)].rstrip() + "\u2026"
    return s


@dataclass(frozen=True)
class CursorPhase:
    """Time-derived animation parameters for one rendered frame."""
    time: float = 0.0
    scale: float = 1.0
    ring_scale: float = 1.0
    alpha: float = 1.0
    shake_x: float = 0.0
    shake_y: float = 0.0
    progress: float = 0.0
    click_pulse: float = 0.0
    tilt: float = 0.0


@dataclass(frozen=True)
class CursorFrame:
    state: CursorState = CursorState.IDLE
    visible: bool = True
    x: float = 0.0
    y: float = 0.0
    target: tuple[float, float] | None = None
    color: str = "#FF6233"
    palette: tuple[str, str, str] = ("#FF6233", "#FF8F61", "#E34A1C")
    color_hi: str = "#FF8F61"
    color_deep: str = "#E34A1C"
    level: float = 0.0
    message: str = ""
    icon: str = "drop"
    age: float = 0.0
    duration: float | None = None
    phase: CursorPhase = field(default_factory=CursorPhase)
    timestamp: float = 0.0
    trail: tuple[tuple[float, float, float, float], ...] = ()

    @property
    def ring_scale(self) -> float:
        return self.phase.ring_scale

    @property
    def alpha(self) -> float:
        return self.phase.alpha

    @property
    def scale(self) -> float:
        return self.phase.scale

    @property
    def progress(self) -> float:
        return self.phase.progress

    @property
    def tilt(self) -> float:
        return self.phase.tilt

    @property
    def click_pulse(self) -> float:
        return self.phase.click_pulse

    @property
    def shake(self) -> tuple[float, float]:
        return (self.phase.shake_x, self.phase.shake_y)


# ---------------------------------------------------------------------------
# Pure flight math (ported from Freefall Flight.swift: quadratic Bezier
# arcing up the screen, cubic easing, trail samples).
# ---------------------------------------------------------------------------

def ease_in_out_cubic(u: float) -> float:
    u = min(max(float(u), 0.0), 1.0)
    if u < 0.5:
        return 4.0 * u * u * u
    return 1.0 - ((-2.0 * u + 2.0) ** 3) / 2.0


def flight_duration(distance: float) -> float:
    d = max(0.0, float(distance))
    # Freefall uses d/900 clamped [0.55, 1.2]; slightly snappier for X11.
    return min(max(d / 1200.0, 0.22), 0.85)


def flight_plan(start: tuple[float, float], target: tuple[float, float],
                at: float = 0.0) -> dict[str, Any]:
    sx, sy = float(start[0]), float(start[1])
    tx, ty = float(target[0]), float(target[1])
    dx, dy = tx - sx, ty - sy
    d = max(0.001, math.hypot(dx, dy))
    mx, my = (sx + tx) / 2.0, (sy + ty) / 2.0
    nx, ny = -dy / d, dx / d
    if ny > 0 or (ny == 0 and nx > 0):
        nx, ny = -nx, -ny
    lift = min(d * 0.22, 110.0)
    cx, cy = mx + nx * lift, my + ny * lift
    return {
        "start": (sx, sy), "control": (cx, cy), "target": (tx, ty),
        "duration": flight_duration(d), "start_time": float(at),
    }


def flight_point(plan: dict[str, Any], u: float) -> tuple[float, float, float]:
    """Position + tilt at linear progress ``u`` (0..1)."""
    x, y, tilt, _scale = flight_pose(plan, u)
    return (x, y, tilt)


def flight_pose(plan: dict[str, Any], u: float) -> tuple[float, float, float, float]:
    """(x, y, tilt_deg, scale) at linear progress ``u`` (0..1)."""
    u = min(max(float(u), 0.0), 1.0)
    e = ease_in_out_cubic(u)
    sx, sy = plan["start"]
    cx, cy = plan["control"]
    tx, ty = plan["target"]
    a, b, c = (1 - e) * (1 - e), 2 * (1 - e) * e, e * e
    x = a * sx + b * cx + c * tx
    y = a * sy + b * cy + c * ty
    tan_x = 2 * (1 - e) * (cx - sx) + 2 * e * (tx - cx)
    tan_y = 2 * (1 - e) * (cy - sy) + 2 * e * (ty - cy)
    angle = math.degrees(math.atan2(tan_y, tan_x)) + 135.0 if (tan_x or tan_y) else 0.0
    while angle > 180:
        angle -= 360
    while angle < -180:
        angle += 360
    w = math.sin(math.pi * u)
    tilt = max(-40.0, min(40.0, angle * w))
    scale = 1.0 + 0.12 * w
    return (x, y, tilt, scale)


# ---------------------------------------------------------------------------
# Event mapping
# ---------------------------------------------------------------------------

_ERROR_EVENTS = {
    "action-failed": "Action failed",
    "blocked": "Blocked",
    "denied-risky": "Needs approval",
    "guide-refused": "Guide mode only",
    "provider-error": "Provider error",
    "provider-timeout": "Provider timeout",
    "deadline": "Time limit",
    "repeat-limit": "Too many repeats",
    "usage-limit": "Usage limit",
    "no-frame": "No screen frame",
    "verify-error": "Verifier error",
    "unverified": "Not verified",
    "error": "Something went wrong",
}

_NEGATIVE_VERIFY = ("not verified", "unverified", "rejected", "failed",
                    "error", "invalid")


def state_from_session_event(kind: str, text: str = "", args=None,
                             ) -> CursorState | None:
    """Map a session event name/text/args to a cursor state (pure).

    Returns ``None`` for events that should not change the cursor (e.g.
    unrelated log events).  Session states passed as event kind are also
    recognized (idle/running/paused-by-user/stopped/...).
    """
    k = str(kind or "").strip().lower().replace("_", "-")
    t = str(text or "").strip().lower()
    if not k:
        return None
    if k in ("instruction", "perceived", "perceive", "plan", "planning",
             "thinking", "steer", "steered"):
        return CursorState.THINKING
    if k in ("preparing", "action", "working", "executed", "executing",
             "overlay", "speak", "dry-run"):
        return CursorState.WORKING
    if k in ("planner-done", "done", "complete", "completed", "finished"):
        if any(neg in t for neg in _NEGATIVE_VERIFY):
            return CursorState.ERROR
        return CursorState.DONE
    if k == "verify":
        if any(neg in t for neg in _NEGATIVE_VERIFY):
            return CursorState.ERROR
        if "verified" in t or "accepted" in t or "ok" in t:
            return CursorState.DONE
        return CursorState.THINKING
    if k in _ERROR_EVENTS:
        return CursorState.ERROR
    if k in ("stopped", "takeover", "paused", "pause", "paused-by-user",
             "stopped-by-user", "stopped_by", "stopped-by"):
        return CursorState.PAUSED
    if k in ("listening", "listen"):
        return CursorState.LISTENING
    if k in ("idle", "ready"):
        return CursorState.IDLE
    if k in ("running", "active", "started", "start"):
        return CursorState.THINKING
    if k in ("stopped-by-stop", "stopped-by-takeover"):
        return CursorState.PAUSED
    if k in ("stopped_by=paused", "stopped-by=paused"):
        return CursorState.PAUSED
    if k in ("stopped_by=stop", "stopped-by=stop"):
        return CursorState.PAUSED
    return None


def _extract_coords(args) -> tuple[float, float] | None:
    if args is None:
        return None
    data = getattr(args, "args", args)
    if isinstance(data, (tuple, list)) and len(data) >= 2:
        x, y = data[0], data[1]
        if isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                and not isinstance(x, bool) and not isinstance(y, bool):
            return (float(x), float(y))
        return None
    if isinstance(data, dict):
        for xk, yk in (("x", "y"), ("x1", "y1")):
            x, y = data.get(xk), data.get(yk)
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                    and not isinstance(x, bool) and not isinstance(y, bool):
                return (float(x), float(y))
    return None


def _coords_from_text(text: str) -> tuple[float, float] | None:
    s = str(text or "")
    mx = re.search(r"(?:^|[^A-Za-z0-9_])x\s*[=:]\s*(-?\d+(?:\.\d+)?)", s)
    my = re.search(r"(?:^|[^A-Za-z0-9_])y\s*[=:]\s*(-?\d+(?:\.\d+)?)", s)
    if mx and my:
        return (float(mx.group(1)), float(my.group(1)))
    return None


def _extract_action_kind(args, text: str = "", fallback: str = "action") -> str:
    if isinstance(args, dict) and isinstance(args.get("kind"), str):
        return args["kind"]
    ak = getattr(args, "kind", None)
    if isinstance(ak, str) and ak:
        return ak
    if isinstance(args, (tuple, list)) and args and isinstance(args[0], str):
        return args[0]
    m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_-]*)", str(text or ""))
    if m:
        return m.group(1).lower()
    return fallback


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

class CursorStateMachine:
    """Thread-safe cursor state machine with deterministic precedence.

    Precedence: paused > error > listening > thinking > working > done > idle.
    ``set_listening(True)`` and explicit note_* calls clear conflicting
    transient states so user/agent intent transitions are intuitive:
    speaking overrides idle/thinking; a new action/plan clears errors/done.
    """

    def __init__(self, *,
                 done_timeout: float = DONE_TIMEOUT_S,
                 error_timeout: float = ERROR_TIMEOUT_S,
                 working_timeout: float = WORKING_TIMEOUT_S,
                 error_shake: float = ERROR_SHAKE_S):
        self.done_timeout = max(0.05, float(done_timeout))
        self.error_timeout = max(0.05, float(error_timeout))
        self.working_timeout = max(0.05, float(working_timeout))
        self.error_shake = max(0.0, float(error_shake))
        self._lock = threading.RLock()

        self._session_state = "idle"
        self._listening_active = False
        self._voice_level = 0.0
        self._paused = False
        self._paused_message = "Paused"
        self._error = False
        self._error_message = ""
        self._error_started = 0.0
        self._error_until = 0.0
        self._done = False
        self._done_message = ""
        self._done_until = 0.0
        self._thinking = False
        self._working = False
        self._working_kind = ""
        self._working_label = ""
        self._working_until = 0.0
        self._working_fallback = CursorState.IDLE
        self._click_time: float | None = None
        self._pointer: tuple[float, float] = (0.0, 0.0)
        self._pointer_known = False
        self._flight: dict[str, Any] | None = None
        self._flight_started = 0.0
        self._current_state = CursorState.IDLE
        self._state_since = time.monotonic()
        self._last_now = self._state_since
        self._frame = self._build_frame(self._last_now)
        self._transition_log: list[tuple[float, CursorState, CursorState]] = []

    # -- introspection -------------------------------------------------
    @property
    def state(self) -> CursorState:
        with self._lock:
            return self._current_state

    @property
    def frame(self) -> CursorFrame:
        with self._lock:
            return self._frame

    @property
    def transitions(self) -> list[tuple[float, CursorState, CursorState]]:
        with self._lock:
            return list(self._transition_log)

    @property
    def pointer(self) -> tuple[float, float]:
        with self._lock:
            return self._pointer

    def snapshot(self) -> CursorFrame:
        with self._lock:
            return self._frame

    # -- inputs --------------------------------------------------------
    def set_pointer(self, x, y) -> None:
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return
        with self._lock:
            self._pointer = (fx, fy)
            self._pointer_known = True

    def set_voice_level(self, level) -> float:
        try:
            lv = float(level)
        except (TypeError, ValueError):
            lv = 0.0
        if not math.isfinite(lv):
            lv = 0.0
        lv = min(1.0, max(0.0, lv))
        with self._lock:
            self._voice_level = lv
        return lv

    def set_listening(self, active: bool, level=None) -> CursorFrame:
        with self._lock:
            active = bool(active)
            self._listening_active = active
            if level is not None:
                self.set_voice_level(level)
            if active:
                # A fresh utterance dismisses stale pause/error/done.
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
            elif level is None:
                self._voice_level = 0.0
            return self._tick_locked(None)

    def set_session_state(self, state: str) -> CursorFrame:
        key = str(state or "").strip().lower().replace("_", "-")
        with self._lock:
            self._session_state = key
            if key in ("idle", "ready", "stopped-idle"):
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
                self._thinking = False
                self._working = False
                self._flight = None
            elif key in ("running", "active", "started"):
                self._paused = False
                self._paused_message = "Paused"
                self._error = False
                self._done = False
                self._working = False
                self._flight = None
                self._thinking = True
            elif key in ("paused-by-user", "paused", "stopped",
                         "stopped-by-stop", "takeover"):
                self._paused = True
                self._paused_message = "Paused"
                self._error = False
                self._done = False
                self._thinking = False
                self._working = False
                self._flight = None
                self._listening_active = False
            elif key in ("listening", "listen"):
                self._paused = False
                self._error = False
                self._done = False
                self._listening_active = True
            elif key in ("thinking",):
                self._paused = False
                self._error = False
                self._done = False
                self._working = False
                self._thinking = True
            elif key in ("working",):
                self._paused = False
                self._error = False
                self._done = False
                self._thinking = False
                self._working = True
                self._working_until = (time.monotonic() + self.working_timeout)
            elif key in ("done", "completed", "complete"):
                self._paused = False
                self._error = False
                self._thinking = False
                self._working = False
                self._done = True
                self._done_message = "Done"
                self._done_until = time.monotonic() + self.done_timeout
            return self._tick_locked(None)

    def note_idle(self) -> CursorFrame:
        with self._lock:
            self._paused = False
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._thinking = False
            self._working = False
            self._flight = None
            self._listening_active = False
            self._session_state = "idle"
            return self._tick_locked(None)

    def note_thinking(self, text: str = "") -> CursorFrame:
        with self._lock:
            self._paused = False
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._working = False
            self._flight = None
            self._thinking = True
            return self._tick_locked(None)

    def note_working(self, target=None, kind: str = "action",
                     text: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_working_locked(target, kind, text, now)
            return self._tick_locked(now)

    def note_paused(self, text: str = "") -> CursorFrame:
        with self._lock:
            self._paused = True
            self._paused_message = sanitize_message(text) or "Paused"
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._thinking = False
            self._working = False
            self._flight = None
            self._listening_active = False
            return self._tick_locked(None)

    def note_error(self, message: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_error_locked(message or "Something went wrong", now)
            return self._tick_locked(now)

    def note_done(self, text: str = "") -> CursorFrame:
        now = time.monotonic()
        with self._lock:
            self._enter_done_locked(text or "Done", now)
            return self._tick_locked(now)

    def note_action(self, kind: str, args=None, text: str = "") -> CursorFrame:
        """Record an action: fly to extracted target coords and emit a click
        pulse for click-like actions."""
        now = time.monotonic()
        with self._lock:
            target = _extract_coords(args)
            if target is None and isinstance(args, dict):
                target = _coords_from_text(text)
            # Clamp leniently against negative coordinates; screen clamp is
            # the renderer's job.
            if target is not None:
                target = (max(0.0, target[0]), max(0.0, target[1]))
            kind_s = str(kind or "action").strip() or "action"
            label = text or kind_s.replace("_", " ")
            self._enter_working_locked(target, kind_s, label, now)
            if any(tok in kind_s.lower() for tok in ("click", "press", "tap")):
                self._click_time = now
            return self._tick_locked(now)

    def handle_event(self, kind: str, text: str = "", args=None,
                     now: float | None = None) -> CursorFrame:
        """Feed one session event into the state machine (thread-safe)."""
        evt = str(kind or "").strip().lower().replace("_", "-")
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            state = state_from_session_event(evt, text, args)
            if state is None:
                return self._tick_locked(now)
            if state == CursorState.IDLE:
                return self.note_idle()
            if state == CursorState.LISTENING:
                return self.set_listening(True)
            if state == CursorState.PAUSED:
                return self.note_paused(text or "Paused")
            if state == CursorState.ERROR:
                default = _ERROR_EVENTS.get(evt, "Something went wrong")
                msg = sanitize_message(text) or default
                self._enter_error_locked(msg, now)
                return self._tick_locked(now)
            if state == CursorState.DONE:
                msg = sanitize_message(text) or "Done"
                self._enter_done_locked(msg, now)
                return self._tick_locked(now)
            if state == CursorState.THINKING:
                self._paused = False
                self._error = False
                self._error_message = ""
                self._done = False
                self._done_message = ""
                self._working = False
                self._flight = None
                self._thinking = True
                return self._tick_locked(now)
            if state == CursorState.WORKING:
                action_kind = _extract_action_kind(args, text, fallback=evt)
                target = _extract_coords(args)
                if target is None:
                    target = _coords_from_text(text)
                if target is not None:
                    target = (max(0.0, target[0]), max(0.0, target[1]))
                label = {"executed": action_kind, "dry-run": "Dry run",
                         "overlay": "Overlay", "speak": "Speak",
                         }.get(evt, action_kind.replace("_", " "))
                self._enter_working_locked(target, action_kind, label, now)
                if evt == "executed" and any(
                        tok in action_kind.lower()
                        for tok in ("click", "press", "tap")):
                    self._click_time = now
                if evt == "dry-run":
                    self._click_time = None
                return self._tick_locked(now)
            return self._tick_locked(now)

    def _enter_working_locked(self, target, kind: str, label: str, now: float):
        self._paused = False
        self._error = False
        self._error_message = ""
        self._done = False
        self._done_message = ""
        self._thinking = False
        self._working = True
        self._working_kind = str(kind or "action")
        self._working_label = sanitize_message(label or self._working_kind)
        self._working_until = now + self.working_timeout
        self._working_fallback = (
            CursorState.THINKING
            if self._session_state in ("running", "thinking", "active")
            else CursorState.IDLE
        )
        if target is not None:
            tx, ty = float(target[0]), float(target[1])
            start = self._pointer if self._pointer_known else (tx, ty)
            self._flight = flight_plan(start, (tx, ty), now)
            self._flight_started = now
        else:
            self._flight = None

    def _enter_error_locked(self, message: str, now: float):
        self._paused = False
        self._done = False
        self._done_message = ""
        self._thinking = False
        self._working = False
        self._flight = None
        self._error = True
        self._error_message = sanitize_message(message) or "Something went wrong"
        self._error_started = now
        self._error_until = now + self.error_timeout

    def _enter_done_locked(self, message: str, now: float):
        self._paused = False
        self._error = False
        self._error_message = ""
        self._thinking = False
        self._working = False
        self._flight = None
        self._done = True
        self._done_message = sanitize_message(message) or "Done"
        self._done_until = now + self.done_timeout

    # -- ticking / frame construction ---------------------------------
    def tick(self, now: float | None = None) -> CursorFrame:
        now = time.monotonic() if now is None else float(now)
        if not math.isfinite(now):
            now = time.monotonic()
        with self._lock:
            return self._tick_locked(now)

    def _tick_locked(self, now: float | None) -> CursorFrame:
        if now is None:
            now = time.monotonic()
        now = float(now)
        self._last_now = now
        # Auto timeouts.
        if self._error and now >= self._error_until:
            self._error = False
            self._error_message = ""
        if self._done and now >= self._done_until:
            self._done = False
            self._done_message = ""
        if self._working and now >= self._working_until:
            self._working = False
            self._flight = None
            if self._working_fallback == CursorState.THINKING:
                self._thinking = True
            self._working_fallback = CursorState.IDLE

        chosen = CursorState.IDLE
        for cand in STATE_PRECEDENCE:
            if cand == CursorState.PAUSED and self._paused:
                chosen = cand
                break
            if cand == CursorState.ERROR and self._error:
                chosen = cand
                break
            if cand == CursorState.LISTENING and self._listening_active:
                chosen = cand
                break
            if cand == CursorState.THINKING and self._thinking:
                chosen = cand
                break
            if cand == CursorState.WORKING and self._working:
                chosen = cand
                break
            if cand == CursorState.DONE and self._done:
                chosen = cand
                break
        if chosen != self._current_state:
            prev = self._current_state
            self._current_state = chosen
            self._state_since = now
            self._transition_log.append((now, prev, chosen))
            del self._transition_log[:-256]
        self._frame = self._build_frame(now)
        return self._frame

    def _build_frame(self, now: float) -> CursorFrame:
        state = self._current_state
        style = STATE_STYLES[state]
        age = max(0.0, now - self._state_since)
        duration: float | None = None
        x, y = self._pointer
        if not self._pointer_known:
            x, y = 0.0, 0.0
        target = None
        trail: tuple[tuple[float, float, float, float], ...] = ()
        phase = CursorPhase(time=now)

        if state == CursorState.IDLE:
            phase = CursorPhase(
                time=now, scale=1.0 + 0.04 * math.sin(2 * math.pi * now / 3.6),
                ring_scale=1.0, alpha=1.0)
            msg = ""
        elif state == CursorState.LISTENING:
            lv = self._voice_level
            ring = 1.0 + 0.90 * lv + 0.06 * math.sin(2 * math.pi * now * 2.2)
            phase = CursorPhase(time=now, scale=1.0, ring_scale=ring, alpha=1.0)
            msg = "Listening"
            duration = self.working_timeout if self._working else None
        elif state == CursorState.THINKING:
            a = 0.80 + 0.20 * (0.5 + 0.5 * math.sin(2 * math.pi * 1.6 * age))
            scale = 1.0 + 0.05 * math.sin(2 * math.pi * 1.1 * age)
            phase = CursorPhase(time=now, scale=scale,
                                ring_scale=1.0 + 0.12 * math.sin(
                                    2 * math.pi * 1.6 * age),
                                alpha=a, progress=min(1.0, age / 1.2))
            msg = "Thinking"
        elif state == CursorState.WORKING:
            duration = self.working_timeout
            msg = self._working_label
            progress = 0.0
            tilt = 0.0
            scale = 1.0
            if self._flight is not None:
                plan = self._flight
                fprot = min(max((now - self._flight_started)
                                / max(0.001, plan["duration"]), 0.0), 1.0)
                fx, fy, tilt, scale = flight_pose(plan, fprot)
                x, y = fx, fy
                target = plan["target"]
                progress = fprot
                # Trail samples behind the drop (ported trail shape).
                if fprot < 1.0:
                    samples = []
                    for i in range(1, 5):
                        tt = (now - i * 0.022 - self._flight_started)
                        u0 = tt / max(0.001, plan["duration"])
                        if u0 <= 0.0:
                            break
                        tx_, ty_, _, _ = flight_pose(plan, u0)
                        k = (i - 1) / 3.0
                        samples.append((tx_, ty_, 7.0 - 4.0 * k, 0.40 * (1.0 - k)))
                    trail = tuple(samples)
                if now >= self._flight_started + plan["duration"]:
                    x, y = plan["target"]
            else:
                progress = min(1.0, age / max(0.05, self.working_timeout))
            pulse = 0.0
            if self._click_time is not None:
                dt = now - self._click_time
                if 0.0 <= dt < 0.35:
                    pulse = 1.0 - (dt / 0.35)
            phase = CursorPhase(time=now, scale=scale,
                                ring_scale=1.0 + 0.25 * pulse, alpha=1.0,
                                progress=progress, click_pulse=pulse, tilt=tilt)
        elif state == CursorState.PAUSED:
            phase = CursorPhase(time=now, scale=1.0, ring_scale=1.12,
                                alpha=1.0)
            msg = self._paused_message or "Paused"
        elif state == CursorState.ERROR:
            elapsed = max(0.0, now - self._error_started)
            sx = sy = 0.0
            if elapsed < self.error_shake:
                decay = 1.0 - elapsed / self.error_shake
                sx = math.sin(elapsed * 2 * math.pi * 22.0) * 7.0 * decay
                sy = math.sin(elapsed * 2 * math.pi * 15.0) * 2.5 * decay
            phase = CursorPhase(
                time=now, scale=1.0, ring_scale=1.0 + 0.18 * max(
                    0.0, 1.0 - elapsed / max(0.05, self.error_shake)),
                alpha=1.0, shake_x=sx, shake_y=sy,
                progress=min(1.0, elapsed / max(0.05, self.error_shake)))
            msg = self._error_message
            duration = self.error_timeout
        else:  # DONE
            ring = 1.0 + 0.35 * (1.0 - math.exp(-age * 8.0))
            bounce = 1.0 + 0.14 * math.sin(
                min(1.0, age / 0.35) * math.pi)
            phase = CursorPhase(time=now, scale=bounce, ring_scale=ring,
                                alpha=1.0, progress=min(1.0, age / 0.35))
            msg = self._done_message
            duration = self.done_timeout

        if state == CursorState.WORKING and self._flight is None:
            target = None
        color = style["color"]
        return CursorFrame(
            state=state, visible=True, x=x, y=y, target=target,
            color=color, palette=(color, style["hi"], style["deep"]),
            color_hi=style["hi"], color_deep=style["deep"],
            level=self._voice_level, message=sanitize_message(msg) if msg else "",
            icon=style["icon"], age=age, duration=duration, phase=phase,
            timestamp=now, trail=trail,
        )

    def _last_paused_message(self) -> str:
        return "Paused"

    # -- integration-friendly aliases ---------------------------------
    def on_event(self, kind, text="", args=None, now=None):
        return self.handle_event(kind, text, args, now)

    def on_state(self, state):
        return self.set_session_state(state)

    def on_thinking(self):
        return self.note_thinking()

    def on_verifier_thinking(self):
        return self.note_thinking()

    def on_action(self, action, args=None):
        """Pre-execution flight hook: accepts Action, dict, or (kind, args)."""
        if args is not None:
            return self.note_action(str(action), args)
        if isinstance(action, dict):
            kind = str(action.get("kind", "action"))
            a = {k: v for k, v in action.items() if k != "kind"}
            return self.note_action(kind, a)
        kind = str(getattr(action, "kind", action))
        a = getattr(action, "args", None)
        text = ""
        describe = getattr(action, "describe", None)
        if callable(describe):
            try:
                text = describe()
            except Exception:
                text = ""
        return self.note_action(kind, a, text)

    def on_listening(self, active, level=None):
        return self.set_listening(active, level)

    def on_pause(self, text=""):
        return self.note_paused(text)

    def on_resume(self):
        with self._lock:
            self._paused = False
            self._paused_message = "Paused"
            self._error = False
            self._error_message = ""
            self._done = False
            self._done_message = ""
            self._working = False
            self._flight = None
            self._thinking = True
            self._session_state = "running"
            return self._tick_locked(None)

    def on_error(self, msg=""):
        return self.note_error(msg)

    def on_done(self, text=""):
        return self.note_done(text)

    def on_idle(self):
        return self.note_idle()


# ---------------------------------------------------------------------------
# Overlay base + headless renderer
# ---------------------------------------------------------------------------

class CursorOverlay:
    """Common API shared by headless and Tk renderers.

    Integration hooks: ``handle_event(kind, text, args)``,
    ``event_listener(event)`` (accepts session Event/dict),
    ``set_session_state(state)``, ``set_listening(active, level)``,
    ``set_voice_level(level)``, ``note_action(kind, args)`` and the
    ``note_*`` conveniences.
    """
    name = "base"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS):
        self.machine = state_machine or CursorStateMachine()
        self.fps = max(1, min(60, int(fps or DEFAULT_FPS)))
        self._lock = threading.RLock()
        self._started = False
        self._closed = False
        self._hidden = False
        self._updates = 0
        self._last_frame: CursorFrame | None = None
        self.note = ""

    # -- state API -----------------------------------------------------
    def handle_event(self, kind, text="", args=None):
        frame = self.machine.handle_event(kind, text, args)
        self._push(frame)
        return frame

    def event_listener(self, event):
        """Session event_listener-compatible adapter (Event or dict)."""
        if isinstance(event, dict):
            kind = event.get("kind", "")
            text = event.get("text", "")
            args = event.get("args")
            if args is None and "action" in event:
                text = event.get("action") or text
        else:
            kind = getattr(event, "kind", "")
            text = getattr(event, "text", "")
            args = getattr(event, "args", None)
        return self.handle_event(kind, text, args)

    on_session_event = event_listener
    on_event = handle_event

    def set_session_state(self, state):
        return self._push(self.machine.set_session_state(state))

    on_session_state = set_session_state
    on_state = set_session_state

    def set_listening(self, active, level=None):
        return self._push(self.machine.set_listening(active, level))

    on_listening = set_listening

    def on_thinking(self):
        return self._push(self.machine.on_thinking())

    def on_verifier_thinking(self):
        return self._push(self.machine.on_verifier_thinking())

    def on_action(self, action, args=None):
        return self._push(self.machine.on_action(action, args))

    def on_pause(self, text=""):
        return self._push(self.machine.note_paused(text))

    def on_resume(self):
        return self._push(self.machine.on_resume())

    def on_error(self, msg=""):
        return self._push(self.machine.note_error(msg))

    def on_done(self, text=""):
        return self._push(self.machine.note_done(text))

    def on_idle(self):
        return self._push(self.machine.note_idle())

    def set_voice_level(self, level):
        self.machine.set_voice_level(level)
        return self.refresh()

    def note_action(self, kind, args=None, text=""):
        return self._push(self.machine.note_action(kind, args, text))

    def note_thinking(self, text=""):
        return self._push(self.machine.note_thinking(text))

    def note_working(self, target=None, kind="action", text=""):
        return self._push(self.machine.note_working(target, kind, text))

    def note_paused(self, text=""):
        return self._push(self.machine.note_paused(text))

    def note_error(self, message=""):
        return self._push(self.machine.note_error(message))

    def note_done(self, text=""):
        return self._push(self.machine.note_done(text))

    def note_idle(self):
        return self._push(self.machine.note_idle())

    def set_pointer(self, x, y):
        self.machine.set_pointer(x, y)
        return self.refresh()

    def refresh(self, now=None):
        return self._push(self.machine.tick(now))

    tick = refresh

    @property
    def state(self) -> CursorState:
        return self.machine.state

    @property
    def frame(self) -> CursorFrame:
        with self._lock:
            return self._last_frame or self.machine.frame

    @property
    def updates(self) -> int:
        with self._lock:
            return self._updates

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def hidden(self) -> bool:
        with self._lock:
            return self._hidden

    # -- rendering hooks ----------------------------------------------
    def update(self, frame: CursorFrame | None = None):
        if frame is None:
            frame = self.machine.tick()
        with self._lock:
            if self._closed:
                return frame
            self._last_frame = frame
            self._updates += 1
        return frame

    def _push(self, frame: CursorFrame):
        return self.update(frame)

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._started = True
            return True

    def stop(self) -> None:
        with self._lock:
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False

    def hide(self) -> None:
        with self._lock:
            self._hidden = True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._started = False

    def status(self) -> dict:
        return {
            "renderer": self.name,
            "state": self.state.value,
            "started": self.started,
            "closed": self.closed,
            "updates": self.updates,
            "note": self.note,
            "available": self.name != "headless" or "fallback" not in self.note,
        }


class HeadlessCursorOverlay(CursorOverlay):
    """Headless renderer: records frames for tests/logging/in-app use."""
    name = "headless"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS, note: str = "",
                 history: int = 256):
        super().__init__(state_machine=state_machine, fps=fps)
        self.frames: list[CursorFrame] = []
        self.events: list[dict] = []
        self.history_limit = max(1, int(history))
        self.note = note
        self.current_frame: CursorFrame | None = None

    def update(self, frame: CursorFrame | None = None):
        if frame is None:
            frame = self.machine.tick()
        with self._lock:
            if self._closed:
                return frame
            self._last_frame = frame
            self.current_frame = frame
            self._updates += 1
            self.frames.append(frame)
            self.events.append({
                "kind": "cursor_frame", "state": frame.state.value,
                "x": frame.x, "y": frame.y, "message": frame.message,
                "icon": frame.icon, "timestamp": frame.timestamp,
            })
            if len(self.frames) > self.history_limit:
                del self.frames[:-self.history_limit]
            if len(self.events) > max(self.history_limit, 1024):
                del self.events[:-max(self.history_limit, 1024)]
        return frame


# ---------------------------------------------------------------------------
# X11 click-through shaping helper (pure, mockable)
# ---------------------------------------------------------------------------

def _xrectangle_type(ctypes_mod=None):
    import ctypes
    ct = ctypes_mod or ctypes

    class XRectangle(ct.Structure):
        _fields_ = [("x", ct.c_short), ("y", ct.c_short),
                    ("width", ct.c_ushort), ("height", ct.c_ushort)]
    return XRectangle


def apply_click_through(win_id: int, rects=None, *,
                        ctypes_mod=None, x11=None, xext=None, dpy=None,
                        display_name=None, close=True) -> dict:
    """Install an empty X11 ShapeInput region on ``win_id`` (click-through).

    Optionally also sets a bounding region from ``rects``
    (x, y, w, h tuples) so only drawn pixels are visible.  Returns a dict
    with ``ok``/``shape_input``/``shape_bounding``/``error``.  Never raises.

    ``x11``/``xext``/``dpy``/``ctypes_mod`` can be injected for tests.
    """
    result = {"ok": False, "shape_input": False, "shape_bounding": False,
              "error": ""}
    opened = False
    try:
        import ctypes
        ct = ctypes_mod or ctypes

        def _load(names):
            last = None
            for n in names:
                try:
                    return ct.CDLL(n)
                except OSError as exc:
                    last = exc
            raise last or OSError("library unavailable")

        if x11 is None:
            x11 = _load(("libX11.so.6", "libX11.so"))
        if xext is None:
            xext = _load(("libXext.so.6", "libXext.so"))
        x11.XOpenDisplay.restype = ct.c_void_p
        x11.XOpenDisplay.argtypes = [ct.c_char_p]
        x11.XCloseDisplay.argtypes = [ct.c_void_p]
        x11.XFlush.argtypes = [ct.c_void_p]
        if dpy is None:
            name = display_name
            if name is None:
                name = os.environ.get("DISPLAY")
            dpy = x11.XOpenDisplay(name.encode() if isinstance(name, str)
                                   else name)
            if not dpy:
                result["error"] = "XOpenDisplay failed"
                return result
            opened = True
        rect_t = _xrectangle_type(ct)
        xext.XShapeCombineRectangles.argtypes = [
            ct.c_void_p, ct.c_ulong, ct.c_int, ct.c_int, ct.c_int,
            ct.POINTER(rect_t), ct.c_int, ct.c_int, ct.c_int]
        xext.XShapeCombineRectangles.restype = None

        def _combine(kind, boxes, x_off=0, y_off=0):
            arr = None
            n = 0
            if boxes:
                arr = (rect_t * len(boxes))(
                    *[rect_t(int(round(x) + x_off), int(round(y) + y_off),
                             max(0, int(round(w))), max(0, int(round(h))))
                      for (x, y, w, h) in boxes])
                n = len(boxes)
            # kind: 0 ShapeBounding, 2 ShapeInput; op 0 ShapeSet.
            xext.XShapeCombineRectangles(dpy, int(win_id), kind, 0, 0,
                                         arr, n, 0, 0)

        if rects is not None:
            _combine(0, rects)
            result["shape_bounding"] = True
        # Empty input region: all pointer/keyboard events pass through.
        _combine(2, None)
        result["shape_input"] = True
        x11.XFlush(dpy)
        if close and opened:
            x11.XCloseDisplay(dpy)
            opened = False
        result["ok"] = True
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        try:
            if opened and dpy is not None and x11 is not None:
                x11.XCloseDisplay(dpy)
        except Exception:
            pass
        return result


def x11_toplevel_id(win_id: int, *, ctypes_mod=None, x11=None,
                    display_name=None) -> int | None:
    """Find the top-level ancestor X window id via XQueryTree (best effort)."""
    dpy = None
    try:
        import ctypes
        ct = ctypes_mod or ctypes
        if x11 is None:
            for name in ("libX11.so.6", "libX11.so"):
                try:
                    x11 = ct.CDLL(name)
                    break
                except OSError:
                    continue
        if x11 is None:
            return None
        x11.XOpenDisplay.restype = ct.c_void_p
        x11.XOpenDisplay.argtypes = [ct.c_char_p]
        x11.XCloseDisplay.argtypes = [ct.c_void_p]
        x11.XDefaultScreen.restype = ct.c_int
        x11.XDefaultScreen.argtypes = [ct.c_void_p]
        x11.XRootWindow.restype = ct.c_ulong
        x11.XRootWindow.argtypes = [ct.c_void_p, ct.c_int]
        x11.XQueryTree.argtypes = [
            ct.c_void_p, ct.c_ulong, ct.POINTER(ct.c_ulong),
            ct.POINTER(ct.c_ulong), ct.POINTER(ct.POINTER(ct.c_ulong)),
            ct.POINTER(ct.c_uint)]
        name = display_name if display_name is not None \
            else os.environ.get("DISPLAY")
        dpy = x11.XOpenDisplay(name.encode() if isinstance(name, str) else name)
        if not dpy:
            return None
        root = x11.XRootWindow(dpy, x11.XDefaultScreen(dpy))
        win = int(win_id)
        for _ in range(16):
            root_ret, parent_ret = ct.c_ulong(), ct.c_ulong()
            kids = ct.POINTER(ct.c_ulong)()
            n = ct.c_uint(0)
            if not x11.XQueryTree(dpy, win, ct.byref(root_ret),
                                  ct.byref(parent_ret), ct.byref(kids),
                                  ct.byref(n)):
                return None
            if parent_ret.value in (0, root):
                return win
            win = int(parent_ret.value)
        return None
    except Exception:
        return None
    finally:
        try:
            if dpy is not None and x11 is not None:
                x11.XCloseDisplay(dpy)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Tk renderer (X11 system-wide overlay, daemon thread)
# ---------------------------------------------------------------------------

class TkCursorOverlay(CursorOverlay):
    """X11 overlay drawn by Tk in a daemon thread.

    Tk lives entirely in one worker thread (Tcl apartment rule); producer
    threads call the thread-safe state/update methods.  Click-through is
    installed before mapping the window; if it fails the overlay refuses
    to show and ``start()`` raises BackendUnavailable.
    """
    name = "tk"

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS, *,
                 hotspot: tuple[float, float] = _HOTSPOT,
                 require_click_through: bool = True):
        super().__init__(state_machine=state_machine, fps=fps)
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable(
                "Tk cursor overlay requires DISPLAY (X11).")
        try:
            import tkinter as tk  # noqa: F401
        except Exception as exc:
            raise BackendUnavailable(f"tkinter unavailable: {exc}") from exc
        self._tk = None
        self.hotspot = (float(hotspot[0]), float(hotspot[1]))
        self.require_click_through = bool(require_click_through)
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._ready = threading.Event()
        self._error: str | None = None
        self._latest_frame: CursorFrame | None = None
        self._wake_pending = False
        self._visible = True
        self._shape_ok = False
        self._renderer = "tk"
        self.note = ""

    # -- producer-side API --------------------------------------------
    def update(self, frame: CursorFrame | None = None):
        with self._lock:
            if self._closed:
                return frame if frame is not None else self.machine.tick()
            if frame is None:
                frame = self.machine.tick()
            self._last_frame = frame
            self._updates += 1
            self._latest_frame = frame
        self._wake.set()
        return frame

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                self._started = True
                return True
            self._started = True
            self._stop_evt.clear()
            self._ready.clear()
            self._error = None
            self._thread = threading.Thread(
                target=self._run, name="cursor-overlay-tk", daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout=3.0):
            self._error = self._error or "Tk cursor overlay start timed out"
            self._stop_thread()
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        if self._error:
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        self.note = "X11 Tk cursor overlay (click-through via XShape)"
        return True

    def _stop_thread(self):
        self._stop_evt.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive() \
                and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._thread = None

    def stop(self) -> None:
        self._stop_thread()
        with self._lock:
            self._started = False

    def close(self) -> None:
        self._stop_thread()
        with self._lock:
            self._closed = True
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False
            self._visible = True
        self._wake.set()

    def hide(self) -> None:
        with self._lock:
            self._hidden = True
            self._visible = False
        self._wake.set()

    def status(self) -> dict:
        d = super().status()
        d["shape_ok"] = self._shape_ok
        d["error"] = self._error or ""
        return d

    # -- worker thread ------------------------------------------------
    def _run(self):
        root = canvas = None
        tk = None
        try:
            import tkinter as tk_mod
            tk = tk_mod
            root = tk.Tk()
            root.withdraw()
            root.title("OpenSkydive Cursor")
            try:
                root.overrideredirect(True)
            except Exception:
                pass
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            try:
                root.configure(bg="#010203")
            except Exception:
                pass
            try:
                root.attributes("-alpha", 1.0)
            except Exception:
                pass
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
            canvas = tk.Canvas(root, width=72, height=72, bg="#010203",
                               highlightthickness=0, bd=0)
            canvas.pack()
            root.update_idletasks()
            # Install click-through BEFORE mapping the window.
            shape_result = self._install_click_through(root, canvas)
            self._shape_ok = bool(shape_result.get("ok"))
            if self.require_click_through and not self._shape_ok:
                err = shape_result.get("error") or "unknown shape failure"
                raise RuntimeError(f"click-through unavailable: {err}")
            root.deiconify()
            root.update_idletasks()
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            try:
                if root is not None:
                    root.destroy()
            except Exception:
                pass
            self._ready.set()
            with self._lock:
                self._started = False
            return

        self._tk = tk
        self._ready.set()
        interval = 1.0 / self.fps
        shown = True
        try:
            while not self._stop_evt.is_set():
                t0 = time.monotonic()
                try:
                    px, py = root.winfo_pointerxy()
                    self.machine.set_pointer(px, py)
                except Exception:
                    pass
                # Always tick so animations/transitions progress even when no
                # new producer update arrives (fixes frozen overlay).
                frame = self.machine.tick(t0)
                with self._lock:
                    self._last_frame = frame
                    self._latest_frame = frame
                    hidden = self._hidden
                try:
                    if hidden and shown:
                        root.withdraw()
                        shown = False
                    elif not hidden and not shown:
                        root.deiconify()
                        shown = True
                    self._draw(root, canvas, frame, screen_w, screen_h)
                    root.update()
                except Exception:
                    # Never let a paint error kill the overlay loop.
                    pass
                self._wake.clear()
                remaining = interval - (time.monotonic() - t0)
                if remaining > 0:
                    self._wake.wait(remaining)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
        finally:
            try:
                if root is not None:
                    root.destroy()
            except Exception:
                pass
            self._tk = None
            with self._lock:
                self._started = False
            self._ready.set()

    def _install_click_through(self, root, canvas) -> dict:
        # Shape the X window(s) that are actually composited.  Tk's
        # winfo_id() may be a child of the real top-level wrapper.
        rects = self._bounding_shape_rects(72, 72, has_message=False)
        wins = []
        try:
            wid = int(root.winfo_id())
            wins.append(wid)
        except Exception:
            return {"ok": False, "error": "no winfo_id"}
        top = x11_toplevel_id(wins[0])
        if top and top not in wins:
            wins.append(top)
        last = {"ok": False, "error": "no windows shaped"}
        for w in wins:
            last = apply_click_through(w, rects)
            if not last.get("ok"):
                return last
        return last

    @staticmethod
    def _bounding_shape_rects(width: int, height: int,
                              has_message: bool = False) -> list[tuple]:
        """Row-scan rounded blob around the drop + optional message pill.

        The radius is kept tight so the shaped window doesn't show as a big
        opaque black disc behind the drop (only drawn pixels inside shape are
        visible on screen).
        """
        rects: list[tuple[int, int, int, int]] = []
        cx, cy, r = 30.0, 36.0, 24.0
        for yy in range(8, min(height, 66), 2):
            dy = yy + 1 - cy
            if abs(dy) <= r:
                dx = math.sqrt(max(0.0, r * r - dy * dy))
                x0 = int(max(0, cx - dx))
                x1 = int(min(width, cx + dx))
                if x1 > x0:
                    rects.append((x0, yy, x1 - x0, 2))
        if has_message and width > 74:
            # cover full pill border (drawn at x=50..width-4, y=14..58)
            rects.append((48, 12, max(1, width - 52), 50))
        return rects

    def _shape_for_width(self, root, width: int, has_message: bool):
        """Resize-time shape update (click-through input region stays empty)."""
        try:
            rects = self._bounding_shape_rects(width, 72, has_message)
            for wid in {int(root.winfo_id()), x11_toplevel_id(
                    int(root.winfo_id())) or 0}:
                if wid:
                    apply_click_through(wid, rects)
        except Exception:
            pass

    def _draw(self, root, canvas, frame: CursorFrame,
              screen_w: int, screen_h: int):
        state = frame.state
        style = STATE_STYLES[state]
        color, hi, deep = style["color"], style["hi"], style["deep"]
        raw_msg = frame.message or ""
        if raw_msg:
            # X core fonts are not UTF-8 safe; keep display text ASCII-safe.
            raw_msg = raw_msg.encode("latin-1", "replace").decode("latin-1")
        if len(raw_msg) > 30:
            msg = raw_msg[:29] + "…".encode("latin-1","replace").decode("latin-1")
        else:
            msg = raw_msg
        msg = msg[:31]
        width = 72
        if msg:
            width = max(120, min(260, 76 + len(msg) * 7))
        height = 72
        if getattr(self, "_canvas_w", None) != width:
            canvas.configure(width=width, height=height)
            self._canvas_w = width
            self._shape_for_width(root, width, bool(msg))

        hx, hy = self.hotspot
        shake_x, shake_y = frame.shake
        # Clamp animated position into the visible screen.
        fx = max(0.0, min(float(screen_w - 1), float(frame.x)))
        fy = max(0.0, min(float(screen_h - 1), float(frame.y)))
        ox = int(round(fx - hx))
        oy = int(round(fy - hy))
        ox = max(0, min(max(0, screen_w - width), ox))
        oy = max(0, min(max(0, screen_h - height), oy))
        root.geometry(f"{width}x{height}+{ox}+{oy}")
        canvas.delete("all")
        lx = fx - ox + shake_x
        ly = fy - oy + shake_y

        # Trail behind the drop while flying.
        for (tx, ty, diam, alpha) in frame.trail:
            tx_l = tx - ox
            ty_l = ty - oy
            if -20 <= tx_l <= width + 20 and -20 <= ty_l <= height + 20:
                rr = max(1.0, diam / 2.0)
                canvas.create_oval(
                    tx_l - rr, ty_l - rr, tx_l + rr, ty_l + rr,
                    fill=deep, outline="", stipple="gray50" if alpha < 0.3
                    else "")

        # Listening rings scaled by voice level.
        if state == CursorState.LISTENING:
            rs = frame.ring_scale
            for i, mul in enumerate((1.0, 1.45, 1.9)):
                rr = 17.0 * rs * mul
                canvas.create_oval(
                    lx + 18 - rr, ly + 20 - rr, lx + 18 + rr, ly + 20 + rr,
                    outline=hi if i == 0 else color,
                    width=2 if i == 0 else 1)

        # Thinking shimmer dots orbiting the drop.
        if state == CursorState.THINKING:
            for i in range(3):
                ang = frame.phase.time * 3.2 + i * (2 * math.pi / 3)
                px = lx + 18 + math.cos(ang) * 23
                py = ly + 24 + math.sin(ang) * 23
                rr = 2.2 + 1.0 * math.sin(
                    frame.phase.time * 5.0 + i * 1.7)
                fill = hi if i % 2 == 0 else color
                canvas.create_oval(px - rr, py - rr, px + rr, py + rr,
                                   fill=fill, outline="")

        # Teardrop body (tip at hotspot pointing up-left, body down-right).
        sc = frame.scale
        cx, cy = lx + 15.0, ly + 20.0
        pts = [
            (lx, ly),
            (lx + 7, ly + 4), (lx + 15, ly + 7), (lx + 23, ly + 11),
            (lx + 29, ly + 19), (lx + 30, ly + 29), (lx + 25, ly + 38),
            (lx + 17, ly + 43), (lx + 8, ly + 40), (lx + 2, ly + 32),
            (lx + 1, ly + 22),
        ]
        pts = [(cx + (x - cx) * sc, cy + (y - cy) * sc) for (x, y) in pts]
        flat = [v for p in pts for v in p]
        canvas.create_polygon(flat, fill=color, outline=hi, width=2,
                              smooth=True)
        # Small highlight glint.
        canvas.create_oval(lx + 10 * sc, ly + 18 * sc, lx + 17 * sc,
                           ly + 26 * sc, fill=hi, outline="")

        # Done: landing ring + check mark.
        if state == CursorState.DONE:
            rr = 26.0 * frame.ring_scale
            canvas.create_oval(lx + 16 - rr, ly + 20 - rr,
                               lx + 16 + rr, ly + 20 + rr,
                               outline=hi, width=3)
            canvas.create_line(lx + 8, ly + 20, lx + 14, ly + 27,
                               lx + 25, ly + 12, fill="#F3F4F7", width=3,
                               capstyle="round", joinstyle="round")

        # Working: target ring and click pulse at arrival.
        if state == CursorState.WORKING and frame.target is not None:
            rx = frame.target[0] - ox
            ry = frame.target[1] - oy
            if 0 <= rx <= width and 0 <= ry <= height:
                canvas.create_oval(rx - 14, ry - 14, rx + 14, ry + 14,
                                   outline=hi, width=2)
                if frame.click_pulse > 0:
                    pr = 8.0 + 20.0 * (1.0 - frame.click_pulse)
                    canvas.create_oval(rx - pr, ry - pr, rx + pr, ry + pr,
                                       outline=hi, width=2)

        # Paused: two hold bars; Error: alert mark.
        if state == CursorState.PAUSED:
            canvas.create_rectangle(lx + 12, ly + 14, lx + 16, ly + 28,
                                    fill="#15171C", outline="")
            canvas.create_rectangle(lx + 20, ly + 14, lx + 24, ly + 28,
                                    fill="#15171C", outline="")
        elif state == CursorState.ERROR:
            canvas.create_line(lx + 16, ly + 12, lx + 16, ly + 23,
                               fill="#F3F4F7", width=3, capstyle="round")
            canvas.create_oval(lx + 14, ly + 26, lx + 18, ly + 30,
                               fill="#F3F4F7", outline="")

        # Message pill (bounded width).
        if msg:
            canvas.create_rectangle(50, 14, width - 4, 58, fill="#15171C",
                                    outline=color, width=2)
            canvas.create_text(56, 36, anchor="w", fill="#F3F4F7",
                               text=msg, width=max(30, width - 68),
                               font=("TkDefaultFont", 9))


# ---------------------------------------------------------------------------
# Pure-ctypes X11/Xext renderer (no Tk dependency; works without compositor)
# ---------------------------------------------------------------------------

class SystemCursorOverlay(CursorOverlay):
    """System-wide X11 cursor overlay implemented directly with Xlib/Xext.

    Borderless override-redirect always-on-top window, pointer followed via
    XQueryPointer, click-through enforced with XShape (empty ShapeInput),
    bounding shape limited to the drawn blob + message pill.  No focus, no
    grabs, never warps or hides the real pointer.  Runs in a daemon thread;
    all producer methods are thread-safe.  Requires DISPLAY + libX11/libXext;
    ``start()`` raises BackendUnavailable (factory falls back to headless)
    when unavailable or if XShape click-through cannot be installed.
    """
    name = "x11"

    # Xlib constants
    _CW_BACK_PIXEL = 1 << 1
    _CW_OVERRIDE_REDIRECT = 1 << 9
    _SHAPE_BOUNDING = 0
    _SHAPE_INPUT = 2
    _SHAPE_SET = 0
    _SHAPE_UNSORTED = 0
    _COORD_MODE_ORIGIN = 0

    def __init__(self, state_machine: CursorStateMachine | None = None,
                 fps: int = DEFAULT_FPS,
                 hotspot: tuple[float, float] = _HOTSPOT,
                 require_click_through: bool = True):
        super().__init__(state_machine=state_machine, fps=fps)
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable(
                "System cursor overlay requires DISPLAY (X11).")
        self.hotspot = (float(hotspot[0]), float(hotspot[1]))
        self.require_click_through = bool(require_click_through)
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._ready = threading.Event()
        self._error: str | None = None
        self._latest_frame: CursorFrame | None = None
        self._shape_ok = False
        self._visible = True
        self.note = ""

    def update(self, frame: CursorFrame | None = None):
        with self._lock:
            if self._closed:
                return frame if frame is not None else self.machine.tick()
            if frame is None:
                frame = self.machine.tick()
            self._last_frame = frame
            self._updates += 1
            self._latest_frame = frame
        self._wake.set()
        return frame

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                self._started = True
                return True
            self._started = True
            self._stop_evt.clear()
            self._ready.clear()
            self._error = None
            self._thread = threading.Thread(
                target=self._run, name="cursor-overlay-x11", daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout=3.0):
            self._error = self._error or "X11 cursor overlay start timed out"
            self._stop_thread()
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        if self._error:
            with self._lock:
                self._started = False
            raise BackendUnavailable(self._error)
        self.note = "X11 system cursor overlay (click-through via XShape)"
        return True

    def _stop_thread(self):
        self._stop_evt.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive() \
                and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._thread = None

    def stop(self) -> None:
        self._stop_thread()
        with self._lock:
            self._started = False

    def close(self) -> None:
        self._stop_thread()
        with self._lock:
            self._closed = True
            self._started = False

    def show(self) -> None:
        with self._lock:
            self._hidden = False
            self._visible = True
        self._wake.set()

    def hide(self) -> None:
        with self._lock:
            self._hidden = True
            self._visible = False
        self._wake.set()

    def status(self) -> dict:
        d = super().status()
        d["shape_ok"] = self._shape_ok
        d["error"] = self._error or ""
        return d

    # -- worker thread ------------------------------------------------
    def _run(self):
        import ctypes
        ct = ctypes
        x11 = xext = dpy = win = gc = None
        root = 0
        try:
            def _load(names):
                last = None
                for n in names:
                    try:
                        return ct.CDLL(n)
                    except OSError as exc:
                        last = exc
                raise last or OSError("library unavailable")

            x11 = _load(("libX11.so.6", "libX11.so"))
            xext = _load(("libXext.so.6", "libXext.so"))

            class XSetWindowAttributes(ct.Structure):
                _fields_ = [
                    ("background_pixmap", ct.c_ulong),
                    ("background_pixel", ct.c_ulong),
                    ("border_pixmap", ct.c_ulong),
                    ("border_pixel", ct.c_ulong),
                    ("bit_gravity", ct.c_int),
                    ("win_gravity", ct.c_int),
                    ("backing_store", ct.c_int),
                    ("backing_planes", ct.c_ulong),
                    ("backing_pixel", ct.c_ulong),
                    ("save_under", ct.c_int),
                    ("event_mask", ct.c_long),
                    ("do_not_propagate_mask", ct.c_long),
                    ("override_redirect", ct.c_int),
                    ("colormap", ct.c_ulong),
                    ("cursor", ct.c_ulong),
                ]

            class XColor(ct.Structure):
                _fields_ = [("pixel", ct.c_ulong), ("red", ct.c_ushort),
                            ("green", ct.c_ushort), ("blue", ct.c_ushort),
                            ("flags", ct.c_ubyte), ("pad", ct.c_ubyte)]

            class XPoint(ct.Structure):
                _fields_ = [("x", ct.c_short), ("y", ct.c_short)]

            vp, ul, ci = ct.c_void_p, ct.c_ulong, ct.c_int
            x11.XOpenDisplay.restype = vp
            x11.XOpenDisplay.argtypes = [ct.c_char_p]
            x11.XCloseDisplay.argtypes = [vp]
            x11.XDefaultScreen.restype = ci
            x11.XDefaultScreen.argtypes = [vp]
            x11.XRootWindow.restype = ul
            x11.XRootWindow.argtypes = [vp, ci]
            x11.XDefaultColormap.restype = ul
            x11.XDefaultColormap.argtypes = [vp, ci]
            x11.XAllocColor.restype = ci
            x11.XAllocColor.argtypes = [vp, ul, ct.POINTER(XColor)]
            x11.XCreateSimpleWindow.restype = ul
            x11.XCreateSimpleWindow.argtypes = [vp, ul, ci, ci,
                                                ct.c_uint, ct.c_uint,
                                                ct.c_uint, ul, ul]
            x11.XChangeWindowAttributes.argtypes = [
                vp, ul, ul, ct.POINTER(XSetWindowAttributes)]
            x11.XStoreName.argtypes = [vp, ul, ct.c_char_p]
            x11.XSelectInput.argtypes = [vp, ul, ct.c_long]
            x11.XMapRaised.argtypes = [vp, ul]
            x11.XUnmapWindow.argtypes = [vp, ul]
            x11.XRaiseWindow.argtypes = [vp, ul]
            x11.XMoveResizeWindow.argtypes = [vp, ul, ci, ci,
                                              ct.c_uint, ct.c_uint]
            x11.XDestroyWindow.argtypes = [vp, ul]
            x11.XCreateGC.restype = vp
            x11.XCreateGC.argtypes = [vp, ul, ul, vp]
            x11.XFreeGC.argtypes = [vp, vp]
            x11.XSetForeground.argtypes = [vp, vp, ul]
            x11.XSetLineAttributes.argtypes = [vp, vp, ct.c_uint, ci, ci, ci]
            x11.XFlush.argtypes = [vp]
            x11.XSync.argtypes = [vp, ci]
            x11.XDisplayWidth.restype = ci
            x11.XDisplayWidth.argtypes = [vp, ci]
            x11.XDisplayHeight.restype = ci
            x11.XDisplayHeight.argtypes = [vp, ci]
            x11.XQueryPointer.restype = ci
            x11.XQueryPointer.argtypes = [
                vp, ul, ct.POINTER(ul), ct.POINTER(ul),
                ct.POINTER(ci), ct.POINTER(ci),
                ct.POINTER(ci), ct.POINTER(ci), ct.POINTER(ct.c_uint)]
            x11.XFillPolygon.argtypes = [vp, ul, vp,
                                         ct.POINTER(XPoint), ci, ci, ci]
            x11.XDrawLines.argtypes = [vp, ul, vp,
                                       ct.POINTER(XPoint), ci, ci]
            x11.XDrawArc.argtypes = [vp, ul, vp, ci, ci,
                                     ct.c_uint, ct.c_uint, ci, ci]
            x11.XFillArc.argtypes = [vp, ul, vp, ci, ci,
                                     ct.c_uint, ct.c_uint, ci, ci]
            x11.XFillRectangle.argtypes = [vp, ul, vp, ci, ci,
                                           ct.c_uint, ct.c_uint]
            x11.XDrawRectangle.argtypes = [vp, ul, vp, ci, ci,
                                           ct.c_uint, ct.c_uint]
            x11.XDrawString.argtypes = [vp, ul, vp, ci, ci,
                                        ct.c_char_p, ci]

            # XShape must exist (required for click-through).
            xext.XShapeQueryExtension.restype = ci
            xext.XShapeQueryExtension.argtypes = [
                vp, ct.POINTER(ci), ct.POINTER(ci),
                ct.POINTER(ci), ct.POINTER(ci)]
            xext.XShapeCombineRectangles.argtypes = [
                vp, ul, ci, ci, ci, vp, ci, ci, ci]

            dpy = x11.XOpenDisplay(None)
            if not dpy:
                raise RuntimeError("XOpenDisplay failed")

            screen = x11.XDefaultScreen(dpy)
            root = x11.XRootWindow(dpy, screen)
            win = x11.XCreateSimpleWindow(dpy, root, 0, 0, 72, 72, 0, 0, 0)
            if not win:
                raise RuntimeError("XCreateSimpleWindow failed")
            attr = XSetWindowAttributes()
            attr.override_redirect = 1
            attr.background_pixel = 0x010203
            x11.XChangeWindowAttributes(
                dpy, win,
                self._CW_OVERRIDE_REDIRECT | self._CW_BACK_PIXEL,
                ct.byref(attr))
            x11.XStoreName(dpy, win, b"OpenSkydive Cursor")
            x11.XSelectInput(dpy, win, 0)  # never receive input events
            gc = x11.XCreateGC(dpy, win, 0, None)
            if not gc:
                raise RuntimeError("XCreateGC failed")

            # Probe XShape extension.
            a, b, c, d = ci(), ci(), ci(), ci()
            if not xext.XShapeQueryExtension(
                    dpy, ct.byref(a), ct.byref(b), ct.byref(c), ct.byref(d)):
                raise RuntimeError("XShape extension unavailable")

            colormap = x11.XDefaultColormap(dpy, screen)

            def alloc(hex_color: str) -> int:
                h = hex_color.lstrip("#")
                if len(h) != 6:
                    h = "FF6233"
                rc = XColor()
                rc.red = int(h[0:2], 16) * 257
                rc.green = int(h[2:4], 16) * 257
                rc.blue = int(h[4:6], 16) * 257
                if x11.XAllocColor(dpy, colormap, ct.byref(rc)):
                    return int(rc.pixel)
                return 0xFFFFFF

            colors: dict[str, int] = {}

            def pixel(name: str) -> int:
                if name not in colors:
                    colors[name] = alloc(name)
                return colors[name]

            # Install click-through + bounding shape BEFORE mapping.
            rects = TkCursorOverlay._bounding_shape_rects(72, 72, False)
            shape_res = apply_click_through(win, rects, ctypes_mod=ct,
                                            x11=x11, xext=xext, dpy=dpy,
                                            close=False)
            self._shape_ok = bool(shape_res.get("ok"))
            if self.require_click_through and not self._shape_ok:
                raise RuntimeError(
                    f"click-through unavailable: {shape_res.get('error')}")
            if not self._shape_ok:
                raise RuntimeError(
                    f"XShape click-through unavailable: {shape_res.get('error')}")
            x11.XMapRaised(dpy, win)
            x11.XSync(dpy, 0)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            try:
                if gc and dpy:
                    x11.XFreeGC(dpy, gc)
                if win and dpy:
                    x11.XDestroyWindow(dpy, win)
                if dpy and x11:
                    x11.XCloseDisplay(dpy)
            except Exception:
                pass
            self._ready.set()
            with self._lock:
                self._started = False
            return

        self._ready.set()
        interval = 1.0 / self.fps
        shown = True
        last_raise = 0.0
        canvas_w = 72
        try:
            while not self._stop_evt.is_set():
                t0 = time.monotonic()
                # Live pointer via XQueryPointer (never warps real pointer).
                try:
                    rr, rc, rx, ry, wx, wy = ul(), ul(), ci(), ci(), ci(), ci()
                    mask = ct.c_uint()
                    if x11.XQueryPointer(dpy, root, ct.byref(rr), ct.byref(rc),
                                         ct.byref(rx), ct.byref(ry),
                                         ct.byref(wx), ct.byref(wy),
                                         ct.byref(mask)):
                        self.machine.set_pointer(rx.value, ry.value)
                except Exception:
                    pass
                # Always tick so animations/transitions progress even when no
                # new producer update arrives (fixes frozen overlay).
                frame = self.machine.tick(t0)
                with self._lock:
                    self._last_frame = frame
                    self._latest_frame = frame
                    hidden = self._hidden
                try:
                    if hidden and shown:
                        x11.XUnmapWindow(dpy, win)
                        x11.XFlush(dpy)
                        shown = False
                    elif not hidden and not shown:
                        x11.XMapRaised(dpy, win)
                        x11.XFlush(dpy)
                        shown = True
                    if not hidden:
                        try:
                            sw = int(x11.XDisplayWidth(dpy, screen))
                            sh = int(x11.XDisplayHeight(dpy, screen))
                        except Exception:
                            sw, sh = 1920, 1080
                        if sw <= 0:
                            sw = 1920
                        if sh <= 0:
                            sh = 1080
                        new_w = self._render_frame(
                            x11, ct, dpy, win, root, gc, screen,
                            int(sw), int(sh), frame, pixel, XPoint, ci, ul)
                        if new_w != canvas_w:
                            canvas_w = new_w
                            rects = TkCursorOverlay._bounding_shape_rects(
                                new_w, 72, bool(frame.message))
                            apply_click_through(
                                win, rects, ctypes_mod=ct, x11=x11,
                                xext=xext, dpy=dpy, close=False)
                        x11.XFlush(dpy)
                        if t0 - last_raise > 0.5:
                            x11.XRaiseWindow(dpy, win)
                            last_raise = t0
                except Exception:
                    pass
                self._wake.clear()
                remaining = interval - (time.monotonic() - t0)
                if remaining > 0:
                    self._wake.wait(remaining)
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
        finally:
            try:
                if gc and dpy:
                    x11.XFreeGC(dpy, gc)
                if win and dpy:
                    x11.XDestroyWindow(dpy, win)
                if dpy and x11:
                    x11.XCloseDisplay(dpy)
            except Exception:
                pass
            with self._lock:
                self._started = False
            self._ready.set()

    def _render_frame(self, x11, ct, dpy, win, root, gc, screen,
                      screen_w, screen_h, frame: CursorFrame,
                      pixel, XPoint, ci, ul) -> int:
        state = frame.state
        style = STATE_STYLES[state]
        color, hi, deep = style["color"], style["hi"], style["deep"]
        raw_msg = frame.message or ""
        if raw_msg:
            # X core fonts are not UTF-8 safe; keep display text ASCII-safe.
            raw_msg = raw_msg.encode("latin-1", "replace").decode("latin-1")
        if len(raw_msg) > 30:
            msg = raw_msg[:29] + "…".encode("latin-1","replace").decode("latin-1")
        else:
            msg = raw_msg
        msg = msg[:31]
        width = 72
        if msg:
            width = max(120, min(260, 76 + len(msg) * 7))
        height = 72
        hx, hy = self.hotspot
        shake_x, shake_y = frame.shake
        fx = max(0.0, min(float(screen_w - 1), float(frame.x)))
        fy = max(0.0, min(float(screen_h - 1), float(frame.y)))
        ox = int(round(fx - hx))
        oy = int(round(fy - hy))
        ox = max(0, min(max(0, screen_w - width), ox))
        oy = max(0, min(max(0, screen_h - height), oy))
        x11.XMoveResizeWindow(dpy, win, ox, oy, width, height)

        def set_fg(hexv):
            x11.XSetForeground(dpy, gc, pixel(hexv))

        def set_lw(w):
            x11.XSetLineAttributes(dpy, gc, int(w), 0, 0, 0)

        def fill_arc(cx, cy, r, hexv):
            set_fg(hexv)
            x11.XFillArc(dpy, win, gc, int(cx - r), int(cy - r),
                         int(2 * r), int(2 * r), 0, 360 * 64)

        def draw_arc(cx, cy, r, hexv, lw=1):
            set_fg(hexv)
            set_lw(lw)
            x11.XDrawArc(dpy, win, gc, int(cx - r), int(cy - r),
                         int(2 * r), int(2 * r), 0, 360 * 64)

        def line(x0, y0, x1, y1, hexv, lw=2):
            set_fg(hexv)
            set_lw(lw)
            pts = (XPoint * 2)(XPoint(int(x0), int(y0)),
                               XPoint(int(x1), int(y1)))
            x11.XDrawLines(dpy, win, gc, pts, 2, 0)

        def rect(x, y, w, h, hexv, filled=True, lw=1):
            set_fg(hexv)
            if filled:
                x11.XFillRectangle(dpy, win, gc, int(x), int(y),
                                   max(1, int(w)), max(1, int(h)))
            else:
                set_lw(lw)
                x11.XDrawRectangle(dpy, win, gc, int(x), int(y),
                                   max(1, int(w)), max(1, int(h)))

        lx = fx - ox + shake_x
        ly = fy - oy + shake_y
        # Clear background.
        set_fg("#010203")
        x11.XFillRectangle(dpy, win, gc, 0, 0, width, height)

        for (tx, ty, diam, alpha) in frame.trail:
            txl, tyl = tx - ox, ty - oy
            if -20 <= txl <= width + 20 and -20 <= tyl <= height + 20:
                fill_arc(txl, tyl, max(1.0, diam / 2.0), deep)

        if state == CursorState.LISTENING:
            rs = frame.ring_scale
            # Inner / outer rings per Freefall listening design.
            draw_arc(lx + 18, ly + 20, 17.0 * (1.0 + 0.90 * frame.level),
                     hi, 2)
            draw_arc(lx + 18, ly + 20,
                     17.0 * (1.3 + 1.3 * frame.level), color, 1)

        if state == CursorState.THINKING:
            for i in range(3):
                ang = frame.phase.time * 3.2 + i * (2 * math.pi / 3)
                px = lx + 18 + math.cos(ang) * 23
                py = ly + 24 + math.sin(ang) * 23
                rr = 2.2 + 1.0 * math.sin(frame.phase.time * 5.0 + i * 1.7)
                fill_arc(px, py, max(0.8, rr), hi if i % 2 == 0 else color)

        # Teardrop body (tip at pointer; body down-right).
        sc = frame.scale
        cxw, cyw = lx + 15.0, ly + 20.0
        raw_pts = [
            (lx, ly), (lx + 7, ly + 4), (lx + 15, ly + 7),
            (lx + 23, ly + 11), (lx + 29, ly + 19), (lx + 30, ly + 29),
            (lx + 25, ly + 38), (lx + 17, ly + 43), (lx + 8, ly + 40),
            (lx + 2, ly + 32), (lx + 1, ly + 22), (lx, ly),
        ]
        pts = (XPoint * len(raw_pts))(*[
            XPoint(int(cxw + (x - cxw) * sc), int(cyw + (y - cyw) * sc))
            for (x, y) in raw_pts])
        set_fg(color)
        x11.XFillPolygon(dpy, win, gc, pts, len(raw_pts), 0, 0)
        set_fg(hi)
        set_lw(2)
        x11.XDrawLines(dpy, win, gc, pts, len(raw_pts), 0)
        fill_arc(lx + 13.5 * sc, ly + 22 * sc, 4.0 * sc, hi)

        def poly_line(points, hexv, lw=2):
            set_fg(hexv)
            set_lw(lw)
            arr = (XPoint * len(points))(
                *[XPoint(int(x), int(y)) for x, y in points])
            x11.XDrawLines(dpy, win, gc, arr, len(points), 0)

        if state == CursorState.DONE:
            rr = 26.0 * frame.ring_scale
            draw_arc(lx + 16, ly + 20, rr, hi, 3)
            poly_line([(lx + 8, ly + 20), (lx + 14, ly + 27),
                       (lx + 25, ly + 12)], "#F3F4F7", 3)

        if state == CursorState.WORKING and frame.target is not None:
            rx = frame.target[0] - ox
            ry = frame.target[1] - oy
            if 0 <= rx <= width and 0 <= ry <= height:
                draw_arc(rx, ry, 14, hi, 2)
                if frame.click_pulse > 0:
                    pr = 8.0 + 20.0 * (1.0 - frame.click_pulse)
                    draw_arc(rx, ry, pr, hi, 2)

        if state == CursorState.PAUSED:
            rect(lx + 12, ly + 14, 4, 14, "#15171C")
            rect(lx + 20, ly + 14, 4, 14, "#15171C")
        elif state == CursorState.ERROR:
            line(lx + 16, ly + 12, lx + 16, ly + 23, "#F3F4F7", 3)
            fill_arc(lx + 16, ly + 28, 2.0, "#F3F4F7")

        if msg:
            rect(50, 14, width - 56, 44, "#15171C", filled=True)
            rect(50, 14, width - 54, 44, color, filled=False, lw=2)
            try:
                set_fg("#F3F4F7")
                x11.XDrawString(dpy, win, gc, 56, 40,
                                msg.encode("utf-8", "replace"), len(msg))
            except Exception:
                pass
        return width


_x11_available_cache: dict[str, bool] = {}


def _x11_libs_available() -> bool:
    if "ok" in _x11_available_cache:
        return _x11_available_cache["ok"]
    ok = False
    try:
        import ctypes
        ct = ctypes
        for name in ("libX11.so.6", "libX11.so"):
            try:
                ct.CDLL(name)
                break
            except OSError:
                continue
        else:
            raise OSError("libX11 missing")
        for name in ("libXext.so.6", "libXext.so"):
            try:
                ct.CDLL(name)
                break
            except OSError:
                continue
        else:
            raise OSError("libXext missing")
        ok = True
    except Exception:
        ok = False
    _x11_available_cache["ok"] = ok
    return ok


# ---------------------------------------------------------------------------
# Factory / capability detection
# ---------------------------------------------------------------------------

_DISABLED_VALUES = {"0", "false", "off", "no", "disable", "disabled"}
_ENABLED_VALUES = {"auto", "1", "true", "on", "yes", "enable", "enabled"}


def cursor_overlay_status(env=None, renderer: str = "auto") -> dict:
    env = os.environ if env is None else env
    renderer = (renderer or "auto").lower()
    if renderer == "system":
        renderer = "x11"
    display = env.get("DISPLAY") or ""
    wayland = env.get("WAYLAND_DISPLAY") or ""
    env_flag = str(env.get("OPENSKYDIVE_CURSOR_OVERLAY", "")).strip().lower()
    no_flag = str(env.get("OPENSKYDIVE_NO_CURSOR_OVERLAY", "")).strip().lower()
    disabled = env_flag in _DISABLED_VALUES or \
        no_flag in ("1", "true", "yes", "on")
    tk_ok = False
    if not disabled and renderer == "tk":
        try:
            import tkinter  # noqa: F401
            tk_ok = True
        except Exception:
            tk_ok = False
    x11_ok = False
    if not disabled and display and renderer != "tk":
        x11_ok = _x11_libs_available()
    available = False
    reason = ""
    chosen = "headless"
    if disabled:
        reason = "disabled by environment"
    elif renderer == "headless":
        reason = "headless renderer requested"
    elif not display:
        reason = "no DISPLAY (headless)"
    elif wayland and renderer == "auto":
        reason = "Wayland session: global overlay positioning unsupported"
    elif renderer == "tk":
        if not tk_ok:
            reason = "tkinter unavailable"
        else:
            available = True
            chosen = "tk"
            reason = "X11 display available (Tk)"
    elif not x11_ok:
        reason = "libX11/libXext unavailable"
    else:
        available = True
        chosen = "x11"
        reason = "X11 display available"
    return {
        "available": available,
        "renderer": chosen,
        "display": display,
        "wayland": bool(wayland),
        "tkinter": tk_ok,
        "x11": x11_ok,
        "disabled": disabled,
        "reason": reason,
    }


def cursor_overlay_available(env=None, renderer: str = "auto") -> bool:
    return bool(cursor_overlay_status(env, renderer)["available"])


def _parse_enabled(enabled) -> bool:
    if isinstance(enabled, str):
        v = enabled.strip().lower()
        if v in _DISABLED_VALUES or v == "headless":
            return False
        return True
    return bool(enabled)


def create_cursor_overlay(enabled=True,
                          renderer: str = "auto",
                          fps: int = DEFAULT_FPS,
                          state_machine: CursorStateMachine | None = None,
                          env=None, **kwargs) -> CursorOverlay:
    """Create and start the best available cursor overlay.

    Selection:
    - ``enabled`` false/``"0"``/``"off"`` / env disable -> headless.
    - Wayland / no DISPLAY / missing libs -> headless (documented).
    - X11 -> SystemCursorOverlay (pure ctypes); if start/shape fails ->
      headless with the error note, so the desktop is never blocked.
    - ``renderer="tk"`` selects TkCursorOverlay; ``"headless"`` forces
      headless; ``"system"``/``"x11"`` selects SystemCursorOverlay.
    """
    env_map = os.environ if env is None else env
    env_flag = str(env_map.get("OPENSKYDIVE_CURSOR_OVERLAY", "")).strip().lower()
    if (renderer or "auto").lower() == "auto":
        if env_flag in ("tk",):
            renderer = "tk"
        elif env_flag in ("x11", "system"):
            renderer = "x11"
        elif env_flag == "headless":
            renderer = "headless"
    machine = state_machine or CursorStateMachine()

    def _headless(note: str) -> HeadlessCursorOverlay:
        ov = HeadlessCursorOverlay(
            state_machine=machine, fps=fps, note=note)
        ov.start()
        return ov

    if not _parse_enabled(enabled):
        return _headless("disabled (headless)")

    renderer_l = (renderer or "auto").lower()
    if renderer_l == "system":
        renderer_l = "x11"
    if renderer_l == "headless":
        return _headless("headless renderer requested")

    st = cursor_overlay_status(env_map, renderer_l)
    if not st["available"]:
        return _headless(f"headless fallback: {st['reason']}")

    old_display = os.environ.get("DISPLAY")
    injected = env_map is not os.environ
    try:
        if injected and st["display"]:
            os.environ["DISPLAY"] = st["display"]
        require_ct = kwargs.pop("require_click_through", True)
        if st["renderer"] == "tk":
            overlay = TkCursorOverlay(
                state_machine=machine, fps=fps,
                require_click_through=require_ct)
        else:
            overlay = SystemCursorOverlay(
                state_machine=machine, fps=fps,
                require_click_through=require_ct)
        overlay.start()
        return overlay
    except Exception as exc:
        return _headless(f"headless fallback: {exc}")
    finally:
        if injected:
            if old_display is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = old_display


resolve_cursor_overlay = create_cursor_overlay
