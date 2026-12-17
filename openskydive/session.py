"""Agent session: continuous perception → guarded actions.

Ties together the frame stream (F1), planner provider, safety guard
(F10/F11), input executor with cursor speed (F8), overlay + speech
(F5/F6), instant stop incl. Esc-Esc (F7), user takeover (F9) and the
no-retention privacy default (F12: frames/audio are never written
unless ``retain_frames`` is explicitly opted into).
"""
from __future__ import annotations

import logging
import math
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import logging_utils as _logging_utils
from .actions import Action
from .frames import BackendUnavailable, FrameProducer, LatestFrameBuffer, frame_png
from .redact import redact
from .safety import ActionBlocked, SafetyGuard
from .input_backends import ActionExecutor, ActionPreempted

# Actions allowed in guide mode (never touch the desktop) and actions that
# are still shown live in dry-run because they only draw/speak.
_GUIDE_ALLOWED = {"annotate", "overlay_text", "overlay_style", "speak"}
_DRY_RUN_ALLOWED = {"annotate", "overlay_text", "overlay_style", "speak"}
# Actions handled by the session/overlay rather than the desktop executor.
# Only real desktop executor actions warrant the post-action settle and
# early frame request; wait/overlay/speech do not change the desktop.
_NON_DESKTOP_KINDS = frozenset(
    {"speak", "annotate", "overlay_text", "overlay_style", "wait"}
)
# Pure approach / non-acting actions are exempt from the identical-repeat
# backstop: grounding/proxy models legitimately emit several identical
# moves before a click, and repeated waits are pacing rather than a loop.
_REPEAT_EXEMPT_KINDS = frozenset({"move", "wait"})


def _repeat_signature(action) -> str:
    """Comparable key for repeat-loop detection.

    Pointer clicks with coordinates within an 8px grid cell are treated as
    the same action so grounding jitter (e.g. Dexter returning 1222,181 then
    1222,182 for the same dead click) cannot evade the repeat backstop.
    """
    try:
        if action.kind in ("click", "double_click", "right_click"):
            a = action.args or {}
            if "x" in a and "y" in a:
                gx = int(round(float(a["x"]) / 8.0))
                gy = int(round(float(a["y"]) / 8.0))
                return f"{action.kind}@{gx},{gy}"
    except Exception:
        pass
    try:
        return action.describe()
    except Exception:
        return str(action.kind)


@dataclass
class Event:
    kind: str
    text: str = ""
    action: str = ""
    args: dict | None = None
    ts: float = field(default_factory=time.monotonic)


_MISSING = object()


def _safe_getattr(obj, name: str, default=None):
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _bodies_enabled() -> bool:
    try:
        return bool(_logging_utils.bodies_enabled())
    except Exception:
        return True


def _log_event(type_, event, data=None, *, level=logging.INFO,
               component="session", **ids) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            type_, event, data or {}, level=level, component=component, **ids)
    except Exception:
        pass


def _safe_text_for_log(value, limit: int = 300) -> str:
    try:
        text = _logging_utils.redact(str(value))
    except Exception:
        text = str(value)
    text = " ".join(text.split())
    return text[:limit]


def _provider_name(provider) -> str:
    if provider is None:
        return ""
    return str(_safe_getattr(provider, "name", "") or
               type(provider).__name__)


def _instruction_log_fields(instruction) -> dict:
    try:
        length = len(instruction or "")
    except Exception:
        length = 0
    return {
        "instruction": (instruction if _bodies_enabled() else None),
        "instruction_chars": length,
    }


def _action_brief(action: Action) -> dict:
    try:
        return {
            "kind": action.kind,
            "args": dict(action.args) if isinstance(action.args, dict)
            else action.args,
            "source": getattr(action, "source", ""),
            "describe": action.describe(),
        }
    except Exception:
        return {"kind": _safe_getattr(action, "kind", ""),
                "args": None, "source": "", "describe": ""}


def _frame_meta(frame) -> dict:
    return {
        "seq": _safe_getattr(frame, "seq", None),
        "width": _safe_getattr(frame, "width", None),
        "height": _safe_getattr(frame, "height", None),
        "source": _safe_getattr(frame, "source", None),
    }


def _safe_confidence_value(confidence):
    if confidence is None or isinstance(confidence, bool):
        return None
    try:
        number = float(confidence)
    except Exception:
        return _safe_text_for_log(confidence, 80)
    if not math.isfinite(number):
        return None
    return number


def _format_confidence(confidence) -> str:
    """Format verifier confidence without letting malformed data crash us."""
    if confidence is None:
        return "n/a"
    if isinstance(confidence, bool):
        return "?"
    try:
        number = float(confidence)
    except Exception:
        return "?"
    if not math.isfinite(number):
        return "?"
    return f"{number:.2f}"


_DEFAULT_VERIFICATION_SETTLE_S = 0.35
_NAVIGATION_VERIFICATION_SETTLE_S = 3.5


def _completion_settle_seconds(executed_actions) -> float:
    """Settle time before completion verification sees the post-action UI.

    Browser navigations (open_url/open_app/activate_window, or typing in an
    address/search field then pressing Return/Enter) can take several seconds
    to paint the new page.  Live real52: verifying 0.35s after search Return
    captured the previous page twice and wasted two recovery attempts.
    """
    actions = list(executed_actions or [])
    if not actions:
        return _DEFAULT_VERIFICATION_SETTLE_S
    last = actions[-1]
    kind = str(getattr(last, "kind", "") or "")
    if kind in ("open_url", "open_app", "activate_window"):
        return _NAVIGATION_VERIFICATION_SETTLE_S
    if kind == "key":
        args = getattr(last, "args", {}) or {}
        try:
            keys = [str(k).strip().lower() for k in (args.get("keys") or [])]
        except Exception:
            keys = []
        if keys and keys[-1] in ("return", "enter", "kp_enter"):
            # Typing a URL/query then submitting is a navigation even though
            # the final action kind is merely "key".
            for prev in reversed(actions[-3:-1]):
                if getattr(prev, "kind", "") == "type":
                    return _NAVIGATION_VERIFICATION_SETTLE_S
    return _DEFAULT_VERIFICATION_SETTLE_S


@dataclass
class SessionResult:
    instruction: str
    input_mode: str = "text"
    planned: int = 0
    executed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)
    would_execute: list[str] = field(default_factory=list)  # dry-run preview
    stopped_by: str | None = None   # None | "stop" | "takeover" | "no-frame" | ...
    steered: list[str] = field(default_factory=list)  # mid-task steering texts applied
    frames_produced: int = 0
    frames_consumed: int = 0
    events: list[Event] = field(default_factory=list)
    executed_actions: list[Action] = field(default_factory=list)
    verification: object | None = None
    verified: bool | None = None
    verification_reason: str = ""


@dataclass
class SessionConfig:
    fps: float = 5.0
    cursor_speed: float = 1.0
    retain_frames: bool = False          # OFF by default (privacy, F12)
    output_dir: Path = Path("frames")
    takeover_pause_timeout: float | None = None  # None = wait until resumed
    # Auto-resume after user takeover once the user's pointer stops moving
    # for this many seconds (0/None disables). Explicit resume/stop always win.
    takeover_auto_resume_s: float | None = 10.0
    max_steps: int = 50                 # planner steps per instruction
    frame_wait_timeout: float = 0.5     # max wait for the feed to advance per step
    # Short, steer-preemptible grace before asking the frame producer for an
    # early post-action capture (only used when no newer frame already
    # arrived during the action). Keeps app reaction time bounded without
    # waiting out the rest of a slow 1/fps tick.
    post_action_settle_s: float = 0.05
    max_seconds: float | None = None    # per-instruction wall-clock budget
    usage_limit_s: float | None = None  # cumulative session budget (F13 local analogue)
    max_steers: int = 10             # mid-task steering segments per instruction (F3)
    interruptible_plans: bool = True  # run plans on the chunked-join thread so steers can abandon them (F3)
    max_identical_repeats: int = 3   # stop after N identical consecutive executions (loop backstop); <=0 disables
    execute_chunk: bool = False      # execute full provider chunks per plan (Dexter auto-enables)
    provider_timeout_s: float | None = None  # per-plan-call hang budget
    stream_frames: int = 3               # recent frames sent to plan_stream providers (F1)
    first_frame_timeout: float = 2.0     # initial frame wait (slow sources: portal)
    announce_actions: bool = False           # speak each executed action
    # Control mode (Skydive/Freefall parity): "drive" acts for real;
    # "dry-run" plans and previews but sends no desktop input; "guide"
    # only annotates/speaks and refuses every acting command.
    mode: str = "drive"
    instant_commands: bool = True            # match trivial commands without model
    decider: object | None = None            # optional fast decision backend
    confirm_via_ui: bool = False             # web UI approval card for risky actions
    confirm_timeout_s: float = 30.0          # auto-deny after this long
    # Continuous task-completion verification: when set, the session asks
    # this verifier before accepting planner-done/completion claims.
    verifier: object | None = None
    max_re_verifications: int = 2
    # Private capture target binding (privacy.py) / mode metadata.
    private: object | None = None
    privacy: object | None = None
    # Long-session context compaction (Freefall PR #1173 idea).
    context_window: int = 128000
    compaction_threshold: float = 0.7   # 0 disables compaction
    compaction_keep_turns: int = 2

    def __post_init__(self) -> None:
        self.max_re_verifications = max(0, int(self.max_re_verifications))


def _same_frame_content(a, b) -> bool:
    """True when two perceived frames show the same desktop pixels (used to
    dedupe unchanged stills in the model-facing stream). Frames without raw
    or encoded content are always treated as changed."""
    if (getattr(a, "width", 0) != getattr(b, "width", 0)
            or getattr(a, "height", 0) != getattr(b, "height", 0)):
        return False
    if a.encoded is not None and b.encoded is not None:
        return a.encoded == b.encoded
    if a.pixels is not None and b.pixels is not None:
        return a.pixels == b.pixels
    return False


def _frame_changed_significantly(a, b, *, threshold: float = 0.05) -> bool:
    """True when two frames differ enough to count as visible screen progress.

    Small ambient changes (a blinking cursor, synthetic moving decoration) are
    ignored so an unchanged task screen can stop verification retries early;
    raw pixel buffers are sampled cheaply instead of diffing every byte.
    Encoded-only frames (external screenshot tools) compare conservatively:
    different bytes count as a changed screen so verification still runs.
    """
    if a is None or b is None:
        return True
    if a is b:
        return False
    if (getattr(a, "width", 0) != getattr(b, "width", 0)
            or getattr(a, "height", 0) != getattr(b, "height", 0)):
        return True
    ap = getattr(a, "pixels", None)
    bp = getattr(b, "pixels", None)
    if ap is not None and bp is not None:
        if ap == bp:
            return False
        if len(ap) != len(bp) or not ap:
            return True
        stride = max(1, len(ap) // 2048)
        sa = ap[::stride]
        sb = bp[::stride]
        if sa == sb:
            return False
        total = len(sa)
        if total == 0:
            return True
        diff = sum(1 for x, y in zip(sa, sb) if x != y)
        return (diff / total) >= threshold
    ae = getattr(a, "encoded", None)
    be = getattr(b, "encoded", None)
    if ae is not None and be is not None:
        return ae != be
    return True


def _remember_recent(recent: deque, frame) -> None:
    """Append a perceived frame to the chronological model-facing stream.

    Consecutive pixel-identical frames are collapse-replaced with the newest
    frame instead of being appended: a static page no longer sends 8 copies
    of the same PNG per plan step, while changing frames keep their motion
    history and timestamps."""
    if recent and _same_frame_content(recent[-1], frame):
        recent[-1] = frame
    else:
        recent.append(frame)


def _clamp_coords(action: Action, width: int, height: int) -> Action:
    """Clamp action coordinates into the perceived frame bounds
    (live models hallucinate off-screen coords, e.g. x=3400 on a
    1920-wide screen). No-op when frame dims are unknown."""
    if not width or not height:
        return action
    for key in ("x", "x1"):
        if key in action.args:
            try:
                action.args[key] = max(0, min(width - 1, int(action.args[key])))
            except Exception:
                pass
    for key in ("y", "y1"):
        if key in action.args:
            try:
                action.args[key] = max(0, min(height - 1, int(action.args[key])))
            except Exception:
                pass
    return action


class EscEscDetector:
    """Two Escape presses within `window` seconds => stop (F7)."""

    def __init__(self, window: float = 0.8):
        self.window = window
        self._last: float | None = None

    def feed(self, key: str, now: float | None = None) -> bool:
        if key.strip().lower() not in ("escape", "esc"):
            self._last = None
            return False
        t = time.monotonic() if now is None else now
        hit = self._last is not None and (t - self._last) <= self.window
        self._last = None if hit else t
        return hit


class AgentSession:
    def __init__(self, frame_source, input_backend, provider,
                 guard: SafetyGuard | None = None, overlay=None,
                 speech_output=None, config: SessionConfig | None = None):
        self.session_id = "sess-" + uuid.uuid4().hex[:12]
        self._steer_source = "queue"
        self.frame_source = frame_source
        self.input_backend = input_backend
        self.provider = provider
        # Planner-visible window list (computer-use review steal #1):
        # read lazily per plan call; failures are ignored provider-
        # side, so this is safe for every backend (Wayland raises
        # inside the lister -> context block omitted). Assigned
        # recursively through hybrid/fallback wrappers.
        def _wire_windows(p):
            try:
                p.window_lister = input_backend.list_windows
            except Exception:
                pass
            for _sub in (getattr(p, "llm", None),
                         getattr(p, "realtime", None)):
                if _sub is not None:
                    _wire_windows(_sub)
            for _sub in getattr(p, "providers", []) or []:
                _wire_windows(_sub)

        _wire_windows(provider)
        self.guard = guard or SafetyGuard()
        self.overlay = overlay
        # Optional system-wide stateful cursor overlay (Freefall-style),
        # attached by the CLI after session creation. None is a no-op; all
        # hooks are best-effort and must never disturb the agent loop.
        self.cursor_overlay = None
        self.guidance_overlay = None
        self.recipe_store = None
        self.app_notes = None
        self.routine_store = None
        self.routine_save_name = None
        self.saved_routines: list[str] = []
        self.speech_output = speech_output
        self.config = config or SessionConfig()
        if self.config.mode not in ("drive", "dry-run", "guide"):
            raise ValueError(
                f"unknown mode: {self.config.mode!r} "
                "(expected drive, dry-run or guide)")
        self._last_scroll: tuple[float, str, int] | None = None
        self.executor = ActionExecutor(input_backend, self.config.cursor_speed,
                                       poll=self._steer_pending)
        self.history: list[str] = []
        self.events: list[Event] = []
        # Optional UI hook invoked with every Event as it is recorded
        # (live web UI / status consumers). Exceptions never disturb
        # the agent loop.
        self.event_listener = None
        # Optional UI hook invoked with (active, level) whenever the
        # listening active flag changes (including global Ctrl+Space
        # toggles that bypass UI controllers). Exceptions are ignored.
        self.listening_listener = None
        self._listening_notified_active = False
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._esc = EscEscDetector()
        self._expected_pointer = None
        self._set_state("idle")
        self.listening_level = None  # realtime voice activity (None = not listening)
        # Persistent listening (explicit start/stop): while True the
        # listening indicator survives between audio steps — only
        # stop_listening()/stop() clears it, never a step boundary.
        self.listening_active = False
        # Cumulative seconds spent inside run_instruction (acting +
        # listening while running). Local analogue of Skydive usage
        # limits drawn from a plan allowance (F13); see usage_report().
        self.usage_used_s = 0.0
        # Conversational memory (F3 steering): rendered prior turns
        # ("user: ..." / "agent: ...") fed to the planner alongside
        # executed-action descriptions. In-memory only (F12).
        self.conversation: list[str] = []
        self._steer_queue: deque[str] = deque()
        self._steer_applied = 0  # steers applied in the current run
        # Optional external queue (CLI type-ahead inbox): lines typed
        # while a task runs are drained as steering between steps.
        self.steer_inbox = None
        self._sync_provider_mode_hint()
        if _logging_active():
            try:
                cfg = self.config
                provider_model = (
                    _safe_getattr(self.provider, "model", None)
                    or _safe_getattr(
                        _safe_getattr(self.provider, "llm", None),
                        "model", None)
                )
                data = {
                    "session_id": self.session_id,
                    "provider": _provider_name(self.provider),
                    "provider_model": provider_model,
                    "input_backend": _provider_name(self.input_backend),
                    "verifier": _provider_name(cfg.verifier),
                    "decider": _provider_name(cfg.decider),
                    "mode": cfg.mode,
                    "tier": _safe_getattr(cfg, "tier", None),
                    "fps": cfg.fps,
                    "cursor_speed": cfg.cursor_speed,
                    "retain_frames": cfg.retain_frames,
                    "stream_frames": cfg.stream_frames,
                    "max_steps": cfg.max_steps,
                    "max_seconds": cfg.max_seconds,
                    "usage_limit_s": cfg.usage_limit_s,
                    "max_steers": cfg.max_steers,
                    "max_identical_repeats": cfg.max_identical_repeats,
                    "instant_commands": cfg.instant_commands,
                    "confirm_via_ui": cfg.confirm_via_ui,
                    "confirm_timeout_s": cfg.confirm_timeout_s,
                    "provider_timeout_s": cfg.provider_timeout_s,
                    "max_re_verifications": cfg.max_re_verifications,
                    "takeover_pause_timeout": cfg.takeover_pause_timeout,
                    "takeover_auto_resume_s": cfg.takeover_auto_resume_s,
                    "execute_chunk": cfg.execute_chunk,
                    "private": _safe_getattr(cfg, "private", None),
                    "privacy": _safe_getattr(cfg, "privacy", None),
                    "stop_caps": {
                        "max_steps": cfg.max_steps,
                        "max_steers": cfg.max_steers,
                        "max_seconds": cfg.max_seconds,
                        "usage_limit_s": cfg.usage_limit_s,
                    },
                }
                _log_event("config", "session_init", data,
                           component="session", session_id=self.session_id)
            except Exception:
                pass

    def _set_state(self, state: str, reason: str | None = None) -> None:
        previous = getattr(self, "state", None)
        self.state = state
        if previous != state:
            _log_event(
                "session", "state",
                {"state": state, "previous": previous, "reason": reason},
                component="session",
                session_id=getattr(self, "session_id", None))

    # -- cursor overlay hooks (best-effort, never raise) ---------------
    def _cursor_call(self, method: str, *args, **kwargs):
        overlay = getattr(self, "cursor_overlay", None)
        if overlay is None:
            return None
        fn = getattr(overlay, method, None)
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None

    def _cursor_call_any(self, methods, *args, **kwargs):
        overlay = getattr(self, "cursor_overlay", None)
        if overlay is None:
            return None
        for method in methods:
            fn = getattr(overlay, method, None)
            if callable(fn):
                try:
                    return fn(*args, **kwargs)
                except Exception:
                    return None
        return None

    def _await_cursor_flight(self):
        """Let the own cursor visibly land before executing a pointer action.

        Real X11 overlays implement wait_for_flight; headless/test overlays
        do not, so tests stay fast.  Bounded and interruptible by stop.
        """
        overlay = getattr(self, "cursor_overlay", None)
        fn = getattr(overlay, "wait_for_flight", None) if overlay is not None else None
        if not callable(fn):
            return
        try:
            fn(stop_event=self._stop)
        except Exception:
            pass

    _CURSOR_TERMINAL_EVENTS = frozenset({
        "planner-done", "verify-error", "unverified", "action-failed",
        "blocked", "denied-risky", "guide-refused", "provider-error",
        "provider-timeout", "deadline", "repeat-limit", "usage-limit",
        "error", "no-frame", "stopped", "takeover",
    })
    _CURSOR_TERMINAL_STOPS = frozenset({
        "stop", "takeover", "blocked", "denied", "unverified", "no-frame",
        "deadline", "repeat-limit", "usage-limit", "provider-error",
        "provider-timeout",
    })

    _CURSOR_ERROR_STOPS = frozenset({
        "blocked", "denied", "unverified", "no-frame", "deadline",
        "repeat-limit", "usage-limit", "provider-error", "provider-timeout",
    })
    _CURSOR_ERROR_EVENTS = frozenset({
        "action-failed", "blocked", "denied-risky", "guide-refused",
        "verify-error", "unverified", "provider-error", "provider-timeout",
        "error", "deadline", "repeat-limit", "usage-limit", "no-frame",
    })

    def _cursor_finish_result(self, result: SessionResult) -> None:
        """Finalize the cursor after a run: keep terminal done/error/paused
        states visible, force error when the run failed without a verified
        success, and return to idle only when nothing terminal remains."""
        try:
            events = list(getattr(result, "events", None) or [])
            kinds = [getattr(ev, "kind", "") for ev in events]
            verified = getattr(result, "verified", None)
            stopped_by = getattr(result, "stopped_by", None)
            executed = list(getattr(result, "executed", None) or [])
            blocked = list(getattr(result, "blocked", None) or [])
            denied = list(getattr(result, "denied", None) or [])
            error_msg = ""
            if stopped_by in self._CURSOR_ERROR_STOPS:
                error_msg = (getattr(result, "verification_reason", "")
                             or stopped_by.replace("-", " "))
            elif stopped_by not in ("stop", "takeover") and verified is not True:
                outcome_kinds = {
                    "executed", "action-failed", "blocked", "denied-risky",
                    "guide-refused", "dry-run", "overlay", "speak",
                }
                last_outcome = ""
                for ev in reversed(events):
                    k = getattr(ev, "kind", "")
                    if k in outcome_kinds:
                        last_outcome = k
                        break
                has_error_event = any(
                    k in self._CURSOR_ERROR_EVENTS for k in kinds)
                if (last_outcome in self._CURSOR_ERROR_EVENTS
                        or (not executed and (blocked or denied
                                              or has_error_event))):
                    # The last action failed/was refused (or nothing ran and
                    # an error happened): the run failed even if the planner
                    # later returned no more actions (planner-done).
                    last_err = ""
                    for ev in reversed(events):
                        if getattr(ev, "kind", "") in (
                                self._CURSOR_ERROR_EVENTS | {last_outcome}):
                            last_err = getattr(ev, "text", "") or getattr(
                                ev, "kind", "")
                            break
                    error_msg = last_err or "Something went wrong"
            if error_msg and verified is not True:
                self._cursor_call_any(("on_error",), error_msg)
                return
            if verified is True:
                if "planner-done" not in kinds:
                    self._cursor_call_any(("on_done",), "Done")
                return
            terminal = bool(kinds and any(
                k in self._CURSOR_TERMINAL_EVENTS for k in kinds))
            if stopped_by in self._CURSOR_TERMINAL_STOPS:
                terminal = True
            if not terminal:
                self._cursor_call_any(("on_idle",))
        except Exception:
            pass

    def _log_plan_result(self, *, source: str, actions, status: str = "ok",
                         instruction: str = "", step: int | None = None,
                         instant: bool = False, timed_out: bool = False,
                         error=None, reason: str | None = None,
                         frame=None, mode: str | None = None,
                         extra: dict | None = None) -> None:
        if not _logging_active():
            return
        try:
            action_list = list(actions or [])
            data = {
                "source": source,
                "provider": source,
                "status": status,
                "planned": len(action_list),
                "planned_count": len(action_list),
                "action_count": len(action_list),
                "action_kinds": [
                    _safe_getattr(a, "kind", None) for a in action_list
                ],
                "instant": bool(instant),
                "instant_hit": bool(instant),
                "timed_out": bool(timed_out),
                "reason": reason,
                "error": (_safe_text_for_log(error)
                          if error is not None else None),
                "step": step,
                "mode": mode or self.config.mode,
                "frame": _frame_meta(frame) if frame is not None else None,
            }
            data.update(_instruction_log_fields(instruction))
            if _bodies_enabled():
                data["actions"] = [_action_brief(a) for a in action_list]
            else:
                data["actions"] = None
            if extra:
                data.update(extra)
            ids = {}
            if step is not None:
                ids["step"] = step
            _log_event("plan", "plan_result", data,
                       component="session", session_id=self.session_id, **ids)
        except Exception:
            pass

    def _log_action_outcome(self, action: Action, outcome: str, *,
                            reason: str = "", duration_ms: float = 0.0,
                            step: int | None = None,
                            extra: dict | None = None) -> None:
        if not _logging_active():
            return
        try:
            data = {
                "outcome": outcome,
                "status": outcome,
                "kind": _safe_getattr(action, "kind", None),
                "source": _safe_getattr(action, "source", ""),
                "step": step,
                "mode": self.config.mode,
                "duration_ms": round(float(duration_ms), 3),
                "reason": reason,
                "backend": _provider_name(self.input_backend),
            }
            if _bodies_enabled():
                data["action"] = _safe_getattr(action, "describe",
                                               lambda: "")()
                data["args"] = (dict(action.args)
                                if isinstance(getattr(action, "args", None), dict)
                                else None)
            else:
                data["action"] = None
                data["args"] = None
                args = getattr(action, "args", None)
                data["arg_keys"] = (sorted(str(k) for k in args)
                                    if isinstance(args, dict) else [])
            if extra:
                data.update(extra)
            ids = {}
            if step is not None:
                ids["step"] = step
            _log_event("action", "action_outcome", data,
                       component="session", session_id=self.session_id, **ids)
        except Exception:
            pass

    def _log_result_summary(self, result: SessionResult, duration_s: float,
                            *, input_mode: str) -> None:
        if not _logging_active():
            return
        try:
            verification = getattr(result, "verification", None)
            data = {
                "input_mode": input_mode,
                "mode": self.config.mode,
                "provider": _provider_name(self.provider),
                "planned": result.planned,
                "executed_count": len(result.executed),
                "blocked_count": len(result.blocked),
                "denied_count": len(result.denied),
                "would_execute_count": len(result.would_execute),
                "steered_count": len(result.steered),
                "stopped_by": result.stopped_by,
                "frames_produced": result.frames_produced,
                "frames_consumed": result.frames_consumed,
                "frames": {
                    "produced": result.frames_produced,
                    "consumed": result.frames_consumed,
                },
                "verified": result.verified,
                "verification_reason": result.verification_reason,
                "verification_backend": _safe_getattr(
                    verification, "backend", None),
                "duration_ms": round(duration_s * 1000.0, 3),
                "duration_s": round(duration_s, 3),
            }
            data.update(_instruction_log_fields(result.instruction))
            if _bodies_enabled():
                data.update({
                    "executed": list(result.executed),
                    "blocked": list(result.blocked),
                    "denied": list(result.denied),
                    "would_execute": list(result.would_execute),
                    "steered": list(result.steered),
                })
            else:
                data.update({
                    "executed": None,
                    "blocked": None,
                    "denied": None,
                    "would_execute": None,
                    "steered": None,
                })
            _log_event("session", "result", data,
                       component="session", session_id=self.session_id)
        except Exception:
            pass

    def queue_steer(self, text: str) -> int:
        """Queue a mid-task steering instruction; it takes effect
        between steps of the currently running instruction (or at the
        start of the next one). Returns the pending steer count."""
        text = (text or "").strip()
        if text:
            self._steer_queue.append(text)
            if _logging_active():
                data = {"source": "queue", "reason": "queue_steer",
                        "pending": len(self._steer_queue)}
                if _bodies_enabled():
                    data["text"] = text
                else:
                    data["text"] = None
                data["text_chars"] = len(text)
                _log_event("session", "steer_queued", data,
                           component="session", session_id=self.session_id)
        return len(self._steer_queue)

    def _next_steer(self) -> str | None:
        if self.steer_inbox is not None:
            try:
                line = self.steer_inbox.get_nowait()
            except Exception:
                line = None
            if line and str(line).strip():
                self._steer_source = "inbox"
                return str(line).strip()
        if self._steer_queue:
            self._steer_source = "queue"
            return self._steer_queue.popleft()
        return None

    def _steer_pending(self) -> bool:
        """Non-consuming peek: is a steer waiting that may still be
        applied this run? Used to preempt pacing sleeps, frame waits
        and in-flight plan threads (during-action steering, F3)."""
        if self._steer_applied >= self.config.max_steers:
            return False
        if self._steer_queue:
            return True
        inbox = self.steer_inbox
        if inbox is not None:
            try:
                return not inbox.empty()
            except Exception:
                return False
        return False

    def usage_report(self) -> dict:
        limit = self.config.usage_limit_s
        return {
            "used_s": round(self.usage_used_s, 3),
            "limit_s": limit,
            "remaining_s": (None if limit is None
                            else round(max(0.0, limit - self.usage_used_s), 3)),
            "exhausted": limit is not None and self.usage_used_s >= limit,
        }

    def _release_input(self) -> None:
        """Best-effort release of any held keys/buttons on stop/takeover
        or session teardown.  Never raises; backends without cleanup hooks
        are left alone."""
        executor = getattr(self, "executor", None)
        releaser = getattr(executor, "_release_backend", None)
        if callable(releaser):
            try:
                releaser()
                return
            except Exception:
                pass
        backend = getattr(self, "input_backend", None)
        if backend is None:
            return
        for name in ("release_all", "let_go"):
            fn = getattr(backend, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                break

    # -- control surface (stop button / shortcut / Esc-Esc / REPL) -----
    def stop(self) -> None:
        # Explicit stop also ends persistent listening (the pill
        # stays up only until the user stops it, stops the session,
        # or closes — never merely because a step finished).
        _log_event("session", "stop",
                   {"source": "session.stop", "reason": "explicit stop"},
                   component="session", session_id=self.session_id)
        self.listening_active = False
        self._set_listening(None)
        self._stop.set()
        self._resume.set()
        self._set_state("stopped", "stop")
        self._cursor_call_any(("on_pause",), "Stopped")
        self._release_input()

    def start_listening(self, level: float = 0.0) -> None:
        """Begin persistent listening: the indicator stays up (level
        floored by the widget/overlay bars) until stop_listening(),
        stop(), or close — across audio steps and instructions."""
        self.listening_active = True
        self._set_listening(0.0 if level is None else level)

    def stop_listening(self) -> None:
        """End persistent listening and clear the indicator now."""
        self.listening_active = False
        self._set_listening(None)

    def toggle_listening(self) -> bool:
        """Flip persistent listening; returns the new active state."""
        if self.listening_active:
            self.stop_listening()
        else:
            self.start_listening()
        return self.listening_active

    def toggle(self) -> None:
        if self._stop.is_set():
            self._stop.clear()
            self._set_state("idle")
        else:
            self.stop()

    def resume(self) -> None:
        if hasattr(self.input_backend, "user_moved"):
            self.input_backend.user_moved = False
        self._expected_pointer = self._safe_pointer()
        self._stop.clear()
        self._resume.set()
        if self.state == "paused-by-user":
            self._set_state("running")
        self._cursor_call_any(("on_resume",))

    def handle_key(self, key: str) -> bool:
        if self._esc.feed(key):
            self.stop()
            return True
        return False

    def set_cursor_speed(self, speed: float) -> None:
        self.config.cursor_speed = speed
        self.executor = ActionExecutor(self.input_backend, speed,
                                       poll=self._steer_pending)

    # -- helpers ---------------------------------------------------------
    def _event(self, result: SessionResult, kind: str, text: str = "", action: Action | None = None):
        ev = Event(kind, text, action.describe() if action else "",
                   dict(action.args) if action else None)
        result.events.append(ev)
        self.events.append(ev)
        # Mirror session events into the cursor state machine. A dry-run
        # preview never sends desktop input, so it must not trigger the
        # cursor's working/flight state.
        if kind != "dry-run":
            self._cursor_call_any(("on_event", "handle_event"),
                                  kind, text, ev.args)
        listener = getattr(self, "event_listener", None)
        if callable(listener):
            try:
                listener(ev)
            except Exception:
                pass
        if _logging_active():
            try:
                if _bodies_enabled():
                    data = {"kind": kind, "text": ev.text,
                            "action": ev.action, "args": ev.args}
                else:
                    data = {"kind": kind, "text": None,
                            "action": None, "args": None,
                            "text_chars": len(ev.text or ""),
                            "action_chars": len(ev.action or "")}
                _log_event("session", "session_event", data,
                           component="session",
                           session_id=self.session_id)
            except Exception:
                pass
        return ev

    def set_mode(self, mode: str) -> str:
        """Switch control mode while idle: drive | dry-run | guide."""
        if mode not in ("drive", "dry-run", "guide"):
            raise ValueError(f"unknown mode: {mode!r} "
                             "(expected drive, dry-run or guide)")
        if self.state == "running":
            raise ValueError("Cannot change mode while a task is running")
        self.config.mode = mode
        self._sync_provider_mode_hint()
        return mode

    def _clear_provider_caches(self) -> None:
        """Drop provider-side request caches at the end of a task.

        Best-effort: providers/wrappers without the hook are a no-op and
        a failing hook must never break session teardown."""
        try:
            clearer = getattr(self.provider, "clear_caches", None)
        except Exception:
            return
        if callable(clearer):
            try:
                clearer()
            except Exception:
                pass

    def _maybe_compact_conversation(self, result: SessionResult) -> None:
        """Keep long sessions within the context window via summarized turns."""
        from .compaction import compact_messages
        res = compact_messages(
            self.conversation,
            context_window=getattr(self.config, "context_window", 128000),
            threshold=getattr(self.config, "compaction_threshold", 0.7),
            keep_turns=getattr(self.config, "compaction_keep_turns", 2))
        if res.compacted:
            self.conversation = res.messages
            self._event(
                result, "compaction",
                f"compacted conversation {res.before_tokens}->{res.after_tokens} tokens")

    def _record_recipe_outcome(self, result: SessionResult,
                               instruction: str,
                               executed_actions: list[Action]) -> None:
        """Learn only independently verified successes; penalize bad recipes."""
        store = getattr(self, "recipe_store", None)
        rid = getattr(self.provider, "last_recipe_id", None)
        replanned = bool(getattr(self.provider, "recipe_replanned", False))
        instant_used = any(e.kind == "instant" for e in result.events)
        dry_run = (self.config.mode != "drive"
                   or any(e.kind == "dry-run" for e in result.events))
        ok = (result.verified is True and result.stopped_by is None
              and not result.steered and not result.denied
              and not result.blocked and not dry_run)
        if store is not None:
            if rid:
                if ok and not replanned:
                    try:
                        store.record_success(rid)
                    except Exception:
                        pass
                elif result.stopped_by not in ("stop", "takeover", "deadline",
                                              "no-frame"):
                    try:
                        store.record_failure(rid)
                    except Exception:
                        pass
                if replanned:
                    rid = None
            if ok and not rid and executed_actions and not instant_used:
                try:
                    store.learn(instruction, executed_actions, verified=True)
                except Exception:
                    pass
        rstore = getattr(self, "routine_store", None)
        rname = getattr(self, "routine_save_name", None)
        if (rname and not (store is not None and rid and replanned)
                and rstore is not None and ok and executed_actions):
            try:
                rstore.save(rname, executed_actions, request=instruction,
                            verified=True)
                self.saved_routines.append(str(rname))
                self._event(result, "routine",
                            f"saved routine {rname} ({len(executed_actions)} steps)")
            except Exception:
                pass

    def _fresh_verification_frame(self, buffer, current, *, settle_s: float = 0.35):
        """Prefer a frame captured after UI work settles for verification.

        Click handlers/paint can land just after the frame that triggered the
        action; verifying that stale frame produced false negatives (e.g.
        Compose modal opened but verifier still saw the pre-click page).

        Adaptive settle: poll the live feed instead of blindly sleeping the
        whole settle window.  Once a significantly changed frame arrives,
        wait a short quiescence for continued paint to stop and return the
        newest frame (saves most of the 3.5s navigation settle).  Small
        settles keep a brief post-change quiescence so completion
        verification never races a partial paint.  If the screen never
        changes, retain the original timeout + newer/latest fallback.
        """
        try:
            settle = max(0.0, float(settle_s))
            start = time.monotonic()
            settle_deadline = start + settle
            navigation = settle >= 1.0
            poll_s = 0.04
            quiescence_s = 0.25 if navigation else 0.10
            current_seq = getattr(current, "seq", None)
            observed = current
            observed_seq = current_seq
            changed = False
            quiesce_deadline = None
            stopped = False

            while True:
                now = time.monotonic()
                if self._stop.is_set() or self._steer_pending():
                    stopped = True
                    break
                deadline = (settle_deadline if quiesce_deadline is None
                            else quiesce_deadline)
                remaining = deadline - now
                if remaining <= 0:
                    break
                wait = min(poll_s, remaining)
                poll_start = time.monotonic()
                newer = None
                try:
                    newer = buffer.get_newer_than(
                        observed_seq, timeout=wait)
                except Exception:
                    newer = None
                poll_done = time.monotonic()
                advanced = False
                if (newer is not None
                        and getattr(newer, "seq", None) != observed_seq):
                    prev = observed
                    observed = newer
                    observed_seq = getattr(newer, "seq", None)
                    advanced = True
                    if not changed:
                        if _frame_changed_significantly(current, newer):
                            changed = True
                            quiesce_deadline = min(
                                poll_done + quiescence_s,
                                settle_deadline + quiescence_s)
                    elif _frame_changed_significantly(prev, newer):
                        # Still painting: extend quiescence briefly, capped
                        # so the overall wait stays bounded.
                        quiesce_deadline = min(
                            poll_done + quiescence_s,
                            settle_deadline + quiescence_s)
                if not advanced:
                    elapsed_poll = poll_done - poll_start
                    if elapsed_poll < wait:
                        rem = wait - elapsed_poll
                        while rem > 0:
                            if self._stop.is_set() or self._steer_pending():
                                stopped = True
                                break
                            chunk = min(poll_s, rem)
                            time.sleep(chunk)
                            rem -= chunk
                        if stopped:
                            break

            if stopped:
                return observed
            if observed is not current or observed_seq != current_seq:
                return observed
            newer = buffer.get_newer_than(current_seq, timeout=0.35)
            if newer is not None:
                return newer
            latest = buffer.get_latest(timeout=0.05)
            if latest is not None and getattr(latest, "seq", None) != current_seq:
                return latest
        except Exception:
            pass
        return current

    def _evaluate_completion_verification(
        self,
        result: SessionResult,
        instruction: str,
        frame,
        summary: str,
        attempt: int,
    ) -> str:
        """Verify a pending completion claim before accepting it.

        Returns one of: ``"accepted"``, ``"rejected"``, ``"stopped"`` or
        ``"error"``.  The candidate ``planner-done`` event is passed to
        the verifier but is only emitted to the session event stream by
        the caller once the claim is accepted."""
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            return "stopped"
        verifier = self.config.verifier
        candidate = Event("planner-done", summary)
        verifier_events = list(result.events)
        if self.config.mode == "dry-run" and not any(
            (e.get("kind") if isinstance(e, dict) else getattr(e, "kind", ""))
            == "dry-run"
            for e in verifier_events
        ):
            # Make the preview-only context explicit for verifiers even when
            # no action was previewed in this run.
            verifier_events.insert(
                0, Event("dry-run", "dry-run mode sent no desktop input"))
        verifier_events.append(candidate)
        verify_start = time.perf_counter()
        self._cursor_call_any(("on_verifier_thinking", "on_thinking"))
        try:
            verdict = verifier.verify(
                instruction,
                frame=frame,
                history=list(self.history),
                result_events=verifier_events,
                attempts=attempt,
            )
        except Exception as exc:
            try:
                raw_message = str(exc)
            except Exception:
                raw_message = type(exc).__name__
            message = redact(raw_message)
            result.verified = False
            result.verification_reason = message
            if _logging_active():
                data = {
                    "attempt": attempt,
                    "source": _provider_name(verifier),
                    "backend": _provider_name(verifier),
                    "status": "error",
                    "error": _safe_text_for_log(message),
                    "reason": _safe_text_for_log(message),
                    "duration_ms": (
                        time.perf_counter() - verify_start) * 1000.0,
                    "summary": summary,
                    "mode": self.config.mode,
                }
                data.update(_instruction_log_fields(instruction))
                _log_event("verify", "verify-error", data,
                           component="session", session_id=self.session_id)
            self._event(result, "verify-error", message)
            if self._stop.is_set():
                result.stopped_by = "stop"
                self._event(result, "stopped", "stop requested")
                return "stopped"
            result.stopped_by = "unverified"
            return "error"

        raw_verified = _safe_getattr(verdict, "verified", _MISSING)
        if not isinstance(raw_verified, bool):
            message = (
                "verifier returned an invalid verdict "
                "(missing boolean 'verified')"
            )
            result.verified = False
            result.verification_reason = message
            if _logging_active():
                data = {
                    "attempt": attempt,
                    "source": _provider_name(verifier),
                    "backend": _provider_name(verifier),
                    "status": "error",
                    "error": message,
                    "reason": message,
                    "duration_ms": (
                        time.perf_counter() - verify_start) * 1000.0,
                    "summary": summary,
                    "mode": self.config.mode,
                }
                data.update(_instruction_log_fields(instruction))
                _log_event("verify", "verify-error", data,
                           component="session", session_id=self.session_id)
            self._event(result, "verify-error", message)
            if self._stop.is_set():
                result.stopped_by = "stop"
                self._event(result, "stopped", "stop requested")
                return "stopped"
            result.stopped_by = "unverified"
            return "error"
        verified = raw_verified

        reason_raw = _safe_getattr(verdict, "reason", "")
        if reason_raw is None:
            reason = ""
        elif isinstance(reason_raw, str):
            reason = reason_raw.strip()
        else:
            try:
                reason = str(reason_raw).strip()
            except Exception:
                reason = ""
        backend_raw = (
            _safe_getattr(verdict, "backend", "")
            or _safe_getattr(verifier, "name", "")
            or ""
        )
        try:
            backend = str(backend_raw)
        except Exception:
            backend = "unknown"
        confidence = _safe_getattr(verdict, "confidence", None)

        # A stop that arrived while the verifier was running wins over
        # accepting the completion claim.
        if self._stop.is_set():
            result.verification = verdict
            result.verified = False
            result.verification_reason = reason
            result.stopped_by = "stop"
            if _logging_active():
                data = {
                    "attempt": attempt,
                    "source": _provider_name(verifier),
                    "backend": backend,
                    "verified": False,
                    "raw_verified": raw_verified,
                    "overridden": True,
                    "reason": reason,
                    "confidence": _safe_confidence_value(confidence),
                    "duration_ms": (
                        time.perf_counter() - verify_start) * 1000.0,
                    "summary": summary,
                    "mode": self.config.mode,
                    "outcome": "stopped",
                }
                data.update(_instruction_log_fields(instruction))
                _log_event("verify", "verify", data,
                           component="session", session_id=self.session_id)
            self._event(result, "stopped", "stop requested")
            return "stopped"

        overridden = False
        if verified:
            try:
                from .verify import creation_provenance_error
                creation_err = creation_provenance_error(
                    original_instruction, list(self.history))
            except Exception:
                creation_err = None
            if creation_err:
                verified = False
                overridden = True
                reason = creation_err
        if verified and self.config.mode == "dry-run":
            # Dry-run sends no desktop input, so it can never prove task
            # completion even if a verifier says otherwise.
            verified = False
            overridden = True
            note = "dry-run mode preview only: no desktop input was sent"
            if "dry-run" not in reason.lower():
                reason = f"{note} — {reason}" if reason else note
        result.verified = verified
        result.verification_reason = reason
        if overridden:
            try:
                from .verify import VerificationResult
                latency_raw = _safe_getattr(verdict, "latency_ms", 0.0)
                try:
                    latency = float(latency_raw)
                    if not math.isfinite(latency):
                        latency = 0.0
                except Exception:
                    latency = 0.0
                safe_confidence = (
                    confidence
                    if isinstance(confidence, (int, float))
                    and not isinstance(confidence, bool)
                    else None
                )
                result.verification = VerificationResult(
                    verified=False,
                    reason=reason,
                    confidence=safe_confidence,
                    backend=backend,
                    latency_ms=latency,
                )
            except Exception:
                result.verification = verdict
        else:
            result.verification = verdict

        confidence_text = _format_confidence(confidence)
        status = "verified" if verified else "not verified"
        if _logging_active():
            data = {
                "attempt": attempt,
                "source": _provider_name(verifier),
                "backend": backend,
                "verified": verified,
                "raw_verified": raw_verified,
                "overridden": overridden,
                "reason": reason,
                "confidence": _safe_confidence_value(confidence),
                "duration_ms": (time.perf_counter() - verify_start) * 1000.0,
                "summary": summary,
                "mode": self.config.mode,
                "outcome": "accepted" if verified else "rejected",
            }
            data.update(_instruction_log_fields(instruction))
            _log_event("verify", "verify", data,
                       component="session", session_id=self.session_id)
        self._event(
            result,
            "verify",
            f"attempt {attempt}: {status} "
            f"(backend {backend or 'unknown'}, confidence {confidence_text}) "
            f"— {reason}",
        )
        if self._stop.is_set():
            result.verified = False
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            return "stopped"
        return "accepted" if verified else "rejected"

    @staticmethod
    def _feedback_instruction(base_instruction: str, reason: str,
                              attempt: int) -> str:
        detail = (reason or "completion was not verified").strip()
        return (
            f"{base_instruction}\n\n"
            f"Verifier rejected the previous completion claim "
            f"(attempt {attempt}): {detail}. "
            "Take the corrective actions needed to actually achieve the "
            "requested result; do not report done until the full requested "
            "result is achieved (a single partial step is not completion). "
            "If the newest screenshot already shows the requested result "
            "achieved, reply with empty actions now — the verifier re-checks."
        )

    def _emit_planner_done(self, result: SessionResult, summary: str) -> None:
        if _logging_active():
            data = {
                "summary": summary,
                "source": _provider_name(self.provider),
                "mode": self.config.mode,
                "verified": result.verified,
                "attempts": self.config.max_re_verifications,
            }
            data.update(_instruction_log_fields(result.instruction))
            _log_event("verify", "planner-done", data,
                       component="session", session_id=self.session_id)
        self._event(result, "planner-done", summary)

    def _emit_unverified(self, result: SessionResult, attempts: int) -> None:
        reason = result.verification_reason or "completion was not verified"
        if _logging_active():
            data = {
                "attempts": attempts,
                "reason": reason,
                "source": _provider_name(self.config.verifier),
                "backend": _provider_name(self.config.verifier),
                "verified": False,
                "mode": self.config.mode,
            }
            data.update(_instruction_log_fields(result.instruction))
            _log_event("verify", "unverified", data,
                       component="session", session_id=self.session_id)
        self._event(
            result,
            "unverified",
            f"completion not verified after {attempts} attempt(s): {reason}",
        )
        result.stopped_by = "unverified"

    def _log_verify_retry(self, result: SessionResult, attempt: int,
                          feedback: str) -> None:
        if not _logging_active():
            return
        data = {
            "attempt": attempt,
            "next_attempt": attempt + 1,
            "reason": result.verification_reason,
            "source": _provider_name(self.config.verifier),
            "feedback_chars": len(feedback or ""),
            "mode": self.config.mode,
        }
        data["feedback_instruction"] = (feedback
                                        if _bodies_enabled() else None)
        _log_event("verify", "verify_retry", data,
                   component="session", session_id=self.session_id)

    def _sync_provider_mode_hint(self) -> None:
        """Tell prompt-based planners about the active control mode."""
        hints = {
            "guide": (
                "Mode: guide. Never click, type, scroll, drag, press keys or open "
                "apps. Explain briefly and use annotate/overlay_text/speak to point "
                "the user at what to do; any acting command is refused."
            ),
            "dry-run": (
                "Mode: dry-run. Produce the real action plan; the harness previews "
                "each action without sending desktop input."
            ),
            "drive": "",
        }
        hint = hints.get(self.config.mode, "")
        notes_hint = ""
        notes = getattr(self, "app_notes", None)
        if notes is not None:
            try:
                notes_hint = notes.prompt_block(self._active_window_terms()) or ""
            except Exception:
                notes_hint = ""

        def apply(p, depth=0):
            if p is None or depth > 6:
                return
            for target in (p, getattr(p, "inner", None)):
                if target is None:
                    continue
                try:
                    target.mode_hint = hint
                except Exception:
                    pass
                try:
                    target.app_notes_hint = notes_hint
                except Exception:
                    pass
            for attr in ("llm", "realtime", "inner"):
                nxt = getattr(p, attr, None)
                if nxt is not None and nxt is not p:
                    apply(nxt, depth + 1)
            for sub in getattr(p, "providers", None) or []:
                apply(sub, depth + 1)

        apply(self.provider)

    @staticmethod
    def _active_window_terms() -> list[str]:
        """Terms describing the frontmost X11 window for per-app notes."""
        import os
        import re
        import subprocess
        if not os.environ.get("DISPLAY"):
            return []
        terms: list[str] = []
        try:
            r = subprocess.run(["xdotool", "getactivewindow"],
                               capture_output=True, text=True, timeout=2,
                               stdin=subprocess.DEVNULL)
            wid = (r.stdout or "").strip()
            if not wid:
                return []
            title = subprocess.run(
                ["xdotool", "getwindowname", wid], capture_output=True,
                text=True, timeout=2, stdin=subprocess.DEVNULL).stdout.strip()
            if title:
                terms.append(title)
                for part in re.split(r"\s+-\s+|\s+[|(]\s+|\s+\)", title):
                    if part.strip():
                        terms.append(part.strip())
            cls = subprocess.run(
                ["xprop", "-id", wid, "WM_CLASS"], capture_output=True,
                text=True, timeout=2, stdin=subprocess.DEVNULL).stdout
            terms.extend(re.findall(r'"([^"]+)"', cls or ""))
        except Exception:
            pass
        out = []
        for t in terms:
            if t and t not in out:
                out.append(t)
        return out

    def _safe_pointer(self):
        try:
            return self.input_backend.get_pointer()
        except Exception:
            return None

    def _sync_provider_pointer(self, frame) -> None:
        """Forward the real cursor position (normalized to the frame)
        to providers that consume it (Dexter's observation ``state``).
        Best-effort; walked through hybrid/fallback wrappers."""
        width = getattr(frame, "width", 0) or 0
        if not width:
            return
        pos = self._safe_pointer()
        if pos is None:
            return
        try:
            nx = min(max(float(pos[0]) / width, 0.0), 1.0)
            ny = min(max(float(pos[1]) / max(1, getattr(frame, "height", 0)),
                         0.0), 1.0)
        except Exception:
            return

        def walk(p, depth=0):
            if p is None or depth > 6:
                return
            setter = getattr(p, "set_pointer_norm", None)
            if callable(setter):
                try:
                    setter(nx, ny)
                except Exception:
                    pass
            for attr in ("realtime", "llm"):
                walk(getattr(p, attr, None), depth + 1)
            for sub in (getattr(p, "providers", None) or []):
                walk(sub, depth + 1)

        walk(self.provider)

    def _takeover_detected(self) -> bool:
        if getattr(self.input_backend, "user_moved", False):
            return True
        pos, exp = self._safe_pointer(), self._expected_pointer
        if pos is None or exp is None:
            return False
        return abs(pos[0] - exp[0]) > 8 or abs(pos[1] - exp[1]) > 8

    def _wait_out_takeover(self, result: SessionResult) -> str | None:
        """Returns 'stop'/'takeover' if the instruction must abort, else None.

        While paused, poll the real pointer; once it has been stationary for
        ``takeover_auto_resume_s`` (default 10s) the user has released control
        and the task resumes. Pointer motion keeps extending the idle window;
        explicit stop and takeover abort timeout still win.
        """
        self._set_state("paused-by-user")
        # User input wins immediately: never leave synthetic keys/buttons
        # held down while paused or after aborting.
        self._release_input()
        self._cursor_call_any(("on_pause",), "User took control")
        self._event(result, "takeover",
                    "user took control of the pointer; agent paused (user input wins)")
        self._resume.clear()
        started = time.monotonic()
        deadline = None if self.config.takeover_pause_timeout is None \
            else started + self.config.takeover_pause_timeout
        auto_s_raw = getattr(self.config, "takeover_auto_resume_s", None)
        try:
            auto_s = float(auto_s_raw) if auto_s_raw is not None else 0.0
        except (TypeError, ValueError):
            auto_s = 0.0
        if not math.isfinite(auto_s) or auto_s <= 0:
            auto_s = 0.0
        poll_every = min(0.25, max(0.02, auto_s / 4.0)) if auto_s else 0.25
        last_activity = started
        last_pos = self._safe_pointer() if auto_s else None
        next_pointer_poll = started + poll_every
        while not self._resume.is_set() and not self._stop.is_set():
            now = time.monotonic()
            if deadline is not None and now > deadline:
                return "takeover"
            if auto_s:
                if now >= next_pointer_poll:
                    pos = self._safe_pointer()
                    if pos is not None:
                        if last_pos is not None and (
                                abs(pos[0] - last_pos[0]) > 2
                                or abs(pos[1] - last_pos[1]) > 2):
                            last_activity = now
                        last_pos = pos
                    next_pointer_poll = now + poll_every
                if now - last_activity >= auto_s:
                    try:
                        if hasattr(self.input_backend, "user_moved"):
                            self.input_backend.user_moved = False
                    except Exception:
                        pass
                    self._expected_pointer = self._safe_pointer()
                    self._resume.set()
                    self._set_state("running")
                    self._cursor_call_any(("on_resume",), "User released control")
                    self._event(
                        result, "takeover-resumed",
                        f"user pointer idle for {auto_s:g}s; resuming task")
                    return None
            time.sleep(0.02)
        return "stop" if self._stop.is_set() else None

    def _record_executed(self, result: SessionResult, action: Action) -> None:
        self._expected_pointer = self._safe_pointer()
        risk, _reasons = self.guard.score(action)
        ev_text = f"risk={risk}"
        if action.kind in ("type", "key"):
            ml = self.guard.ml_risk(str(action.args.get("text", "")))
            ev_text += f" ml={ml:.2f}"
        self._event(result, "executed", ev_text, action)
        if action.kind == "scroll":
            self._last_scroll = (
                time.monotonic(),
                str(action.args.get("direction", "down")),
                int(action.args.get("amount", 3) or 3),
            )

    def _mark_dry_run_preview(self, result: SessionResult,
                              action: Action) -> None:
        if self.config.mode == "dry-run" and self.config.verifier is not None:
            self._event(
                result,
                "dry-run",
                "dry-run mode previewed action — no desktop input sent",
                action,
            )

    def _dispatch_overlay(self, result: SessionResult, action: Action) -> None:
        ov = self.overlay
        guidance = getattr(self, "guidance_overlay", None)
        if ov is None and guidance is None:
            return
        a = action.args
        if action.kind == "annotate":
            if guidance is not None:
                try:
                    guidance.annotate(int(a.get("x", 0)), int(a.get("y", 0)),
                                      int(a.get("radius", 28)),
                                      str(a.get("label", "")))
                except Exception:
                    pass
            elif ov is not None:
                ov.annotate(int(a.get("x", 0)), int(a.get("y", 0)),
                            int(a.get("radius", 28)), str(a.get("label", "")))
        elif action.kind == "overlay_text":
            text = str(a.get("text", ""))
            if guidance is not None:
                try:
                    guidance.show_text(
                        text,
                        x=a.get("x"), y=a.get("y"),
                        font_size=a.get("font_size"),
                        timeout=a.get("timeout"))
                except Exception:
                    try:
                        guidance.show_text(text)
                    except Exception:
                        pass
            elif ov is not None:
                ov.show_text(text)

    def _speak(self, result: SessionResult, text: str) -> None:
        audible = False
        if self.speech_output is not None:
            try:
                audible = bool(self.speech_output.speak(text))
            except Exception:
                audible = False
        self._event(result, "speak", text if audible else f"{text} (text only, no TTS)")

    # -- main loop ---------------------------------------------------------
    def _plan_with_timeout(self, instruction, frame, seen, frames=None):
        # Refresh active-app notes for the frontmost app (it may have changed
        # after open_app/activate_window within this task).
        try:
            self._sync_provider_mode_hint()
        except Exception:
            pass
        """Returns (actions, timed_out, error).

        The plan runs on a daemon thread whenever a provider timeout
        is configured OR interruptible_plans is on (default): a hung
        backend cannot stall the session forever (with a timeout),
        and a queued steer abandons the in-flight plan (F3) — the
        late result is dropped in both cases. With interruptible_plans
        off and no timeout, the provider is called directly (legacy
        synchronous behaviour; steers then apply at the next step).

        When `frames` (recent perceived frames, chronological) is given
        and the provider exposes plan_stream, that is used instead of
        single-frame plan (F1 model-facing stream)."""
        self._cursor_call_any(("on_thinking",))
        plan_stream = getattr(self.provider, "plan_stream", None)
        use_stream = plan_stream is not None and bool(frames)

        def _call():
            if use_stream:
                return plan_stream(instruction, list(frames), seen)
            return self.provider.plan(instruction, frame, seen)

        timeout = self.config.provider_timeout_s
        if timeout is None and not self.config.interruptible_plans:
            return _call(), False, None
        box: queue.Queue = queue.Queue(maxsize=1)

        context = _logging_utils.snapshot_context()

        def target():
            with _logging_utils.log_context(**context):
                try:
                    box.put(("ok", _call()))
                except Exception as exc:  # forwarded to the caller thread
                    box.put(("err", exc))

        t = threading.Thread(target=target, daemon=True,
                             name="openskydive-plan")
        t.start()
        status = self._join_plan_thread(t, timeout)
        if status == "stopped":
            return None, True, "stopped"
        if status == "steered":
            return None, True, "steered"
        if status == "alive":
            return None, True, f"provider plan exceeded {timeout}s"
        kind, val = box.get_nowait()
        if kind == "err":
            raise val
        return val, False, None

    def _join_plan_thread(self, t: threading.Thread,
                          timeout: float | None) -> str:
        """Chunked join shared by text and audio plans (F3): returns
        "done" when the thread finished, "stopped" when stop was
        requested, "steered" when a queued steer abandons it (late
        result dropped; daemon thread), or "alive" when the timeout
        expired first. Without a timeout, chunks forever until
        done/stopped/steered — same hang semantics as a direct
        synchronous call, minus the uninterruptibility."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while t.is_alive():
            if self._stop.is_set():
                return "stopped"
            if self._steer_pending():
                return "steered"
            if deadline is None:
                t.join(0.02)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(min(0.02, remaining))
        return "alive" if t.is_alive() else "done"

    def _set_listening(self, level) -> None:
        self.listening_level = level
        setter = getattr(self.overlay, "set_listening", None)
        if setter is not None:
            try:
                setter(level)
            except Exception:
                # Overlay is best-effort (e.g. a Tk overlay touched
                # from the global-grab watcher thread): a visual
                # failure must never kill the session/watcher.
                pass
        active = bool(getattr(self, "listening_active", False)
                      or level is not None)
        self._cursor_call_any(("on_listening", "set_listening"),
                              active, level)
        self._notify_listening_changed(active, level)

    def _notify_listening_changed(self, active: bool, level) -> None:
        """Notify an installed UI listener when listening starts/stops.

        Level-only updates while already listening are ignored so a
        high-rate voice-level stream doesn't spam state broadcasts."""
        active = bool(active)
        if getattr(self, "_listening_notified_active", None) == active:
            return
        self._listening_notified_active = active
        listener = getattr(self, "listening_listener", None)
        if callable(listener):
            try:
                listener(active, level)
            except Exception:
                pass

    def run_audio_instruction(self, chunks, input_mode: str = "voice-audio") -> SessionResult:
        """One audio-driven step: plan from audio chunks against the
        current frame via provider.plan_from_audio(), execute the
        first returned action through the same guard/executor path
        as the text loop, then stop (caller re-invokes per segment).
        Audio itself is never recorded in events (privacy)."""
        run_id = "run-" + uuid.uuid4().hex[:12]
        instruction_id = "instr-" + uuid.uuid4().hex[:12]
        with _logging_utils.log_context(
                session_id=self.session_id, run_id=run_id,
                instruction_id=instruction_id):
            start_t = time.monotonic()
            result = SessionResult(instruction="<audio>", input_mode=input_mode)
            self._steer_applied = 0
            self._set_state("running")
            self._sync_provider_mode_hint()
            if _logging_active():
                data = {
                    "input_mode": input_mode,
                    "mode": self.config.mode,
                    "provider": _provider_name(self.provider),
                    "provider_model": _safe_getattr(
                        self.provider, "model", None),
                    "verifier": _provider_name(self.config.verifier),
                    "audio": {"omitted": True, "source": "input_chunks"},
                }
                data.update(_instruction_log_fields("<audio>"))
                _log_event("session", "run_start", data,
                           component="session", session_id=self.session_id)
            self._event(result, "instruction", "<audio>")
            self._event(result, "input_mode", input_mode)
            self._set_listening(0.0)
            try:
                return self._run_audio_instruction_body(result, chunks, input_mode)
            finally:
                self._release_input()
                # Persistent listening survives the step boundary (the
                # pill stays until explicitly stopped); a plain one-shot
                # audio step clears the level as before. stop() /
                # stop_listening() during the step clear `listening_active`
                # first, so their clear wins here too.
                if self.listening_active:
                    self._set_listening(0.0)
                else:
                    self._set_listening(None)
                self._clear_provider_caches()
                self._log_result_summary(
                    result, time.monotonic() - start_t,
                    input_mode=input_mode)
                self._cursor_finish_result(result)

    def _run_audio_instruction_body(self, result, chunks, input_mode: str = "voice-audio") -> SessionResult:
        try:
            frame = self.frame_source.grab(0)
        except Exception as exc:
            result.stopped_by = "no-frame"
            self._event(result, "error", f"no frame received ({exc})")
            self._set_state("idle")
            return result
        self._event(result, "perceived",
                    f"frame seq={frame.seq} source={frame.source}")
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            self._set_state("idle")
            return result
        plan_from_audio = getattr(self.provider, "plan_from_audio", None)
        if plan_from_audio is None:
            result.stopped_by = "stop"
            self._event(result, "provider-error",
                        "provider has no plan_from_audio()")
            self._set_state("idle")
            return result
        # Interruptible like text plans (F3): on the chunked-join
        # thread path whenever interruptible_plans is on or a provider
        # timeout is configured; a queued steer abandons the slow
        # audio plan (its actions never execute). Opt-out (and no
        # timeout) keeps the legacy direct synchronous call.
        self._cursor_call_any(("on_thinking",))
        timeout = self.config.provider_timeout_s
        pname = _provider_name(self.provider)
        if timeout is None and not self.config.interruptible_plans:
            try:
                actions = plan_from_audio(chunks, frame, list(self.history))
            except Exception as exc:
                result.stopped_by = "stop"
                self._log_plan_result(
                    source=pname, actions=[], status="error",
                    instruction="<audio>", step=0, frame=frame,
                    error=_safe_text_for_log(exc),
                    reason="provider_error")
                self._event(result, "provider-error", str(exc))
                self._set_state("idle")
                return result
        else:
            box: queue.Queue = queue.Queue(maxsize=1)
            context = _logging_utils.snapshot_context()

            def _audio_target():
                with _logging_utils.log_context(**context):
                    try:
                        box.put(("ok", plan_from_audio(
                            chunks, frame, list(self.history))))
                    except Exception as exc:
                        box.put(("err", exc))

            t = threading.Thread(target=_audio_target, daemon=True,
                                 name="openskydive-plan-audio")
            t.start()
            status = self._join_plan_thread(t, timeout)
            if status == "stopped":
                result.stopped_by = "stop"
                self._log_plan_result(
                    source=pname, actions=[], status="stopped",
                    instruction="<audio>", step=0, frame=frame,
                    reason="stop requested")
                self._event(result, "stopped", "stop requested")
                self._set_state("idle")
                return result
            if status == "steered":
                result.stopped_by = "steered"
                self._log_plan_result(
                    source=pname, actions=[], status="steered",
                    instruction="<audio>", step=0, frame=frame,
                    timed_out=True, reason="audio plan abandoned by steer")
                self._event(result, "steered",
                            "audio plan abandoned by queued steer")
                self._set_state("idle")
                return result
            if status == "alive":
                result.stopped_by = "provider-timeout"
                self._log_plan_result(
                    source=pname, actions=[], status="timeout",
                    instruction="<audio>", step=0, frame=frame,
                    timed_out=True, error=f"audio plan exceeded {timeout}s",
                    reason="provider timeout")
                self._event(result, "provider-timeout",
                            f"audio plan exceeded {timeout}s")
                self._set_state("idle")
                return result
            kind, val = box.get_nowait()
            if kind == "err":
                result.stopped_by = "stop"
                self._log_plan_result(
                    source=pname, actions=[], status="error",
                    instruction="<audio>", step=0, frame=frame,
                    error=_safe_text_for_log(val),
                    reason="provider_error")
                self._event(result, "provider-error", str(val))
                self._set_state("idle")
                return result
            actions = val
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._log_plan_result(
                source=pname, actions=[], status="stopped",
                instruction="<audio>", step=0, frame=frame,
                reason="stop requested")
            self._event(result, "stopped", "stop requested")
            self._set_state("idle")
            return result
        result.planned = len(actions)
        self._log_plan_result(
            source=pname, actions=actions, status="ok",
            instruction="<audio>", step=0, frame=frame)
        if not actions:
            summary = "provider returned no actions for audio"
            if self.config.verifier is None:
                self._emit_planner_done(result, summary)
                self._set_state("idle")
                return result
            if self._steer_pending():
                result.stopped_by = "steered"
                self._event(result, "steered",
                            "completion verification deferred by queued steer")
                self._set_state("idle")
                return result
            outcome = self._evaluate_completion_verification(
                result, result.instruction, frame, summary, 1)
            if outcome == "accepted":
                self._emit_planner_done(result, summary)
            elif outcome == "rejected":
                self._emit_unverified(result, 1)
            self._set_state("idle")
            return result
        action = actions[0]
        action_t0 = time.perf_counter() if _logging_active() else 0.0
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            self._set_state("idle")
            return result
        # Evaluate guide refusal and dry-run preview BEFORE the guard so
        # an impossible action never prompts the confirmer or records a
        # risky-action denial.
        guide_refused = (
            self.config.mode == "guide"
            and action.kind not in _GUIDE_ALLOWED)
        dry_run_preview = (
            not guide_refused
            and self.config.mode == "dry-run"
            and action.kind not in _DRY_RUN_ALLOWED)
        if guide_refused:
            result.blocked.append(action.describe())
            self._log_action_outcome(
                action, "guide-refused",
                reason="guide mode refused acting action",
                duration_ms=(time.perf_counter() - action_t0) * 1000.0
                if _logging_active() else 0.0,
                step=0)
            self._event(result, "guide-refused",
                        "Guide mode only points, draws and speaks; no input was sent",
                        action)
            self._set_state("idle")
            return result
        if dry_run_preview:
            result.would_execute.append(action.describe())
            self.history.append(action.describe())
            self._log_action_outcome(
                action, "dry-run", reason="dry-run preview only",
                duration_ms=(time.perf_counter() - action_t0) * 1000.0
                if _logging_active() else 0.0,
                step=0)
            self._event(result, "dry-run",
                        "would execute — dry-run mode sent no input", action)
            self._set_state("idle")
            return result
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            self._set_state("idle")
            return result
        try:
            self.guard.authorize(action)
        except ActionBlocked as exc:
            result.blocked.append(action.describe())
            self._log_action_outcome(
                action, "blocked", reason=_safe_text_for_log(exc.reason),
                duration_ms=(time.perf_counter() - action_t0) * 1000.0
                if _logging_active() else 0.0,
                step=0)
            self._event(result, "blocked", exc.reason, action)
            self._set_state("idle")
            return result
        except PermissionError as exc:
            result.denied.append(action.describe())
            self._log_action_outcome(
                action, "denied", reason=_safe_text_for_log(exc),
                duration_ms=(time.perf_counter() - action_t0) * 1000.0
                if _logging_active() else 0.0,
                step=0)
            self._event(result, "denied-risky", str(exc), action)
            self._set_state("idle")
            return result
        if self._stop.is_set():
            result.stopped_by = "stop"
            self._event(result, "stopped", "stop requested")
            self._set_state("idle")
            return result
        preempted = False
        if action.kind == "speak":
            self._speak(result, str(action.args.get("text", "")))
        elif action.kind in ("annotate", "overlay_text"):
            self._dispatch_overlay(result, action)
            self._event(result, "overlay", action.describe(), action)
        elif action.kind == "overlay_style":
            guidance = getattr(self, "guidance_overlay", None)
            setter = getattr(guidance if guidance is not None else self.overlay,
                             "set_style", None)
            if setter is not None:
                setter(bg=action.args.get("bg"),
                       fg=action.args.get("fg"),
                       font_size=action.args.get("font_size"))
            self._event(result, "overlay", action.describe(), action)
        else:
            self._cursor_call_any(("on_action",), action)
            self._await_cursor_flight()
            try:
                self.executor.execute(action)
            except ActionPreempted:
                preempted = True  # pacing cut short; action happened
            except BackendUnavailable as exc:
                result.blocked.append(action.describe())
                self.history.append(
                    f"FAILED: {action.describe()} — {exc}")
                self._log_action_outcome(
                    action, "action-failed",
                    reason=_safe_text_for_log(exc),
                    duration_ms=(time.perf_counter() - action_t0) * 1000.0
                    if _logging_active() else 0.0,
                    step=0)
                self._event(result, "action-failed", str(exc), action)
                self._set_state("idle")
                return result
        self._record_executed(result, action)
        self._mark_dry_run_preview(result, action)
        result.executed.append(action.describe())
        self.history.append(action.describe())
        self._log_action_outcome(
            action, "executed",
            reason=("pacing preempted by steer" if preempted else ""),
            duration_ms=(time.perf_counter() - action_t0) * 1000.0
            if _logging_active() else 0.0,
            step=0, extra={"preempted": preempted, "executed": True})
        if self.config.announce_actions and action.kind != "speak":
            self._speak(result, action.describe())
        # Audio actions get a single completion verification attempt (no
        # feedback replan): accept emits planner-done, reject/error stops
        # as unverified.
        if self.config.verifier is not None:
            if self._steer_pending():
                result.stopped_by = "steered"
                self._event(result, "steered",
                            "completion verification deferred by queued steer")
                self._set_state("idle")
                return result
            summary = "audio action completed"
            outcome = self._evaluate_completion_verification(
                result, result.instruction, frame, summary, 1)
            if outcome == "accepted":
                self._emit_planner_done(result, summary)
            elif outcome == "rejected":
                self._emit_unverified(result, 1)
        self._set_state("idle")
        return result

    def run_instruction(self, instruction: str, input_mode: str = "text") -> SessionResult:
        """Run an instruction; marks app activity so the idle unload
        timer never fires while work is in progress."""
        run_id = "run-" + uuid.uuid4().hex[:12]
        instruction_id = "instr-" + uuid.uuid4().hex[:12]
        with _logging_utils.log_context(
                session_id=self.session_id, run_id=run_id,
                instruction_id=instruction_id):
            try:
                try:
                    from .server_lifecycle import begin_activity, end_activity
                except Exception:
                    return self._run_instruction_impl(instruction, input_mode)
                try:
                    begin_activity()
                except Exception:
                    return self._run_instruction_impl(instruction, input_mode)
                try:
                    return self._run_instruction_impl(instruction, input_mode)
                finally:
                    try:
                        end_activity()
                    except Exception:
                        pass
            finally:
                self._clear_provider_caches()

    def _run_instruction_impl(self, instruction: str,
                              input_mode: str = "text") -> SessionResult:
        result = SessionResult(instruction=instruction, input_mode=input_mode)
        original_instruction = instruction
        start_t = time.monotonic()
        self._steer_applied = 0
        self._set_state("running")
        self._sync_provider_mode_hint()
        self._expected_pointer = self._safe_pointer()
        if _logging_active():
            data = {
                "input_mode": input_mode,
                "mode": self.config.mode,
                "provider": _provider_name(self.provider),
                "provider_model": (
                    _safe_getattr(self.provider, "model", None)
                    or _safe_getattr(
                        _safe_getattr(self.provider, "llm", None),
                        "model", None)
                ),
                "verifier": _provider_name(self.config.verifier),
                "decider": _provider_name(self.config.decider),
                "fps": self.config.fps,
                "stream_frames": self.config.stream_frames,
                "retain_frames": self.config.retain_frames,
                "max_steps": self.config.max_steps,
                "max_seconds": self.config.max_seconds,
                "usage_limit_s": self.config.usage_limit_s,
                "max_steers": self.config.max_steers,
                "execute_chunk": self.config.execute_chunk,
            }
            data.update(_instruction_log_fields(instruction))
            _log_event("session", "run_start", data,
                       component="session", session_id=self.session_id)
        self._event(result, "instruction", instruction)
        self._event(result, "input_mode", input_mode)
        self.conversation.append(f"user: {instruction}")
        try:
            self._maybe_compact_conversation(result)
        except Exception:
            pass

        buffer = LatestFrameBuffer()
        producer = FrameProducer(self.frame_source, buffer, self.config.fps)
        executed_actions: list[Action] = []
        producer.start()
        try:
            frame = buffer.get_latest(timeout=self.config.first_frame_timeout)
            if frame is None:
                result.stopped_by = "no-frame"
                self._event(result, "error", f"no frame received ({producer.error or 'timeout'})")
                return result
            if self.config.retain_frames:  # explicit opt-in only
                out = self.config.output_dir
                out.mkdir(parents=True, exist_ok=True)
                (out / f"frame-{frame.seq:06d}.png").write_bytes(frame_png(frame))
                self._event(result, "frame-retained(opt-in)", str(out / f"frame-{frame.seq:06d}.png"))

            # Streaming closed loop (F1): plan ONE step from the newest
            # frame, execute it, then wait for the live feed to advance
            # and re-plan from a fresher frame. The whole batch is never
            # executed blind from a single screenshot.
            # Planner history = conversation turns so far + executed actions.
            seen = list(self.conversation) + list(self.history)
            current = frame
            # Recent perceived frames (chronological) for plan_stream
            # providers: the model-facing stream (F1). In-memory only.
            recent: deque = deque(maxlen=max(1, self.config.stream_frames))
            recent.append(current)
            self._event(result, "perceived",
                        f"frame seq={current.seq} source={current.source}")
            steps = 0
            last_desc: str | None = None
            repeat_count = 0
            pending: deque = deque()  # unexecuted chunk actions
            recipe_event_sent = False
            routine_event_sent = False
            loop_instruction = instruction  # planner-facing (steer/feedback)
            instant_eligible = True
            verify_attempt = 1
            # Verification-retry progress tracking: a rejected completion
            # claim only deserves another verifier call if the planner (with
            # feedback) executed an action or the visible screen actually
            # changed. Small ambient frame changes do not count.
            rejected_frame = None
            progress_since_rejection = False
            last_rejection_from_planner_no_actions = False
            while steps < self.config.max_steps:
                if self._stop.is_set():
                    result.stopped_by = "stop"
                    self._event(result, "stopped", "stop requested")
                    break
                if (self.config.max_seconds is not None
                        and time.monotonic() - start_t > self.config.max_seconds):
                    result.stopped_by = "deadline"
                    self._event(result, "deadline",
                                f"exceeded {self.config.max_seconds}s budget")
                    break
                if (self.config.usage_limit_s is not None
                        and self.usage_used_s + (time.monotonic() - start_t)
                        >= self.config.usage_limit_s):
                    result.stopped_by = "usage-limit"
                    self._event(result, "usage-limit",
                                f"usage budget exhausted "
                                f"({self.usage_report()['used_s']}s used, "
                                f"limit {self.config.usage_limit_s}s)")
                    break
                # Mid-task steering (F3): a queued steer changes the
                # instruction between steps and resets the segment's
                # step budget; stop/deadline/usage checks above win.
                if len(result.steered) < self.config.max_steers:
                    nxt = self._next_steer()
                    if nxt is not None:
                        instruction = nxt
                        loop_instruction = nxt
                        verify_attempt = 1
                        instant_eligible = True
                        rejected_frame = None
                        progress_since_rejection = False
                        last_rejection_from_planner_no_actions = False
                        self._steer_applied += 1
                        result.steered.append(nxt)
                        self.conversation.append(f"user: {nxt}")
                        seen.append(f"user: {nxt}")
                        self._event(result, "steer", nxt)
                        if _logging_active():
                            steer_data = {
                                "source": getattr(self, "_steer_source",
                                                  "queue"),
                                "reason": "mid-task steering",
                                "steer_count": self._steer_applied,
                                "step": steps,
                            }
                            steer_data.update(_instruction_log_fields(nxt))
                            _log_event("session", "steer_applied",
                                       steer_data, component="session",
                                       session_id=self.session_id)
                        steps = 0
                        last_desc = None
                        repeat_count = 0
                        pending.clear()  # stale chunk actions must not fire
                if self._takeover_detected():
                    abort = self._wait_out_takeover(result)
                    if abort:
                        result.stopped_by = abort
                        break
                    # After a pause the user may have changed the screen:
                    # refresh the perceived frame before continuing the plan.
                    try:
                        latest = buffer.get_latest(timeout=0.05)
                    except Exception:
                        latest = None
                    if (latest is not None
                            and getattr(latest, "seq", None)
                            != getattr(current, "seq", None)):
                        current = latest
                        recent.append(current)
                        self._event(
                            result, "perceived",
                            f"frame seq={current.seq} source={current.source}")
                    self._set_state("running")
                instant_action = False
                if pending:
                    # Gesture chunk still executing (Dexter-style):
                    # no replan until the chunk is consumed.
                    action = pending.popleft()
                else:
                    instant_hit = None
                    if (instant_eligible and steps == 0
                            and self.config.instant_commands):
                        try:
                            from .instant import instant_actions
                            instant_hit = instant_actions(
                                instruction,
                                width=current.width, height=current.height,
                                pointer=self._safe_pointer(),
                                last_scroll=self._last_scroll,
                                now=time.monotonic(), platform="linux")
                        except Exception:
                            instant_hit = None
                    if instant_hit is not None:
                        actions, intent = instant_hit
                        instant_action = True
                        result.planned += len(actions)
                        self._event(
                            result, "instant",
                            f"matched {intent.kind} without a model call")
                        self._log_plan_result(
                            source="instant", actions=actions, status="ok",
                            instruction=loop_instruction, step=steps,
                            instant=True, frame=current, mode=self.config.mode,
                            reason=f"instant:{intent.kind}")
                    else:
                        pname = _provider_name(self.provider)
                        try:
                            self._sync_provider_pointer(current)
                            actions, timed_out, terr = self._plan_with_timeout(
                                loop_instruction, current, list(seen),
                                frames=list(recent))
                        except Exception as exc:
                            result.stopped_by = "stop"
                            self._log_plan_result(
                                source=pname, actions=[],
                                status="error", instruction=loop_instruction,
                                step=steps, frame=current,
                                error=_safe_text_for_log(exc),
                                reason="provider_error")
                            self._event(result, "provider-error", str(exc))
                            break
                        if timed_out:
                            if terr == "steered":
                                # In-flight plan abandoned for a queued steer;
                                # loop top applies it and replans.
                                self._log_plan_result(
                                    source=pname, actions=[],
                                    status="steered",
                                    instruction=loop_instruction,
                                    step=steps, frame=current,
                                    timed_out=True,
                                    reason="plan abandoned for queued steer")
                                continue
                            if terr == "stopped":
                                result.stopped_by = "stop"
                                self._log_plan_result(
                                    source=pname, actions=[],
                                    status="stopped",
                                    instruction=loop_instruction,
                                    step=steps, frame=current,
                                    timed_out=True, reason="stop requested")
                                self._event(result, "stopped", "stop requested")
                                break
                            result.stopped_by = "provider-timeout"
                            self._log_plan_result(
                                source=pname, actions=[], status="timeout",
                                instruction=loop_instruction, step=steps,
                                frame=current, timed_out=True,
                                error=terr or "provider timeout",
                                reason="provider timeout")
                            self._event(result, "provider-timeout", terr or "")
                            break
                        if self._stop.is_set():
                            result.stopped_by = "stop"
                            self._log_plan_result(
                                source=pname, actions=[],
                                status="stopped",
                                instruction=loop_instruction,
                                step=steps, frame=current,
                                reason="stop requested")
                            self._event(result, "stopped", "stop requested")
                            break
                        result.planned += len(actions)
                        self._log_plan_result(
                            source=pname, actions=actions, status="ok",
                            instruction=loop_instruction, step=steps,
                            frame=current, mode=self.config.mode)
                        if not actions:
                            summary = "planner returned no further actions"
                            if self.config.verifier is None:
                                self._emit_planner_done(result, summary)
                                break
                            if self._steer_pending():
                                # Apply steering instead of verifying a
                                # completion claim the user just overrode.
                                continue
                            if (self.config.mode != "dry-run"
                                    and rejected_frame is not None
                                    and last_rejection_from_planner_no_actions
                                    and not progress_since_rejection):
                                # One feedback-driven planner retry was
                                # already allowed; if it again claims done
                                # with no executed action and no visible
                                # screen progress, another verifier call
                                # cannot change the outcome. Stop fail-closed
                                # before paying for it again.
                                check_frame = current
                                try:
                                    latest = buffer.get_latest(timeout=0.05)
                                except Exception:
                                    latest = None
                                if latest is not None:
                                    check_frame = latest
                                if _frame_changed_significantly(
                                        rejected_frame, check_frame):
                                    progress_since_rejection = True
                                else:
                                    prior_reason = (
                                        result.verification_reason or "").strip()
                                    reason = (
                                        "no progress after rejected "
                                        "verification: planner returned no "
                                        "actions and the screen is unchanged")
                                    if prior_reason:
                                        reason = (
                                            f"{reason} (previous verifier "
                                            f"reason: {prior_reason})")
                                    result.verified = False
                                    result.verification_reason = reason
                                    completed_attempts = max(
                                        1, verify_attempt - 1)
                                    self._emit_unverified(
                                        result, completed_attempts)
                                    break
                            _settle = _completion_settle_seconds(
                                result.executed_actions)
                            current = self._fresh_verification_frame(
                                buffer, current, settle_s=_settle)
                            outcome = self._evaluate_completion_verification(
                                result, original_instruction, current,
                                summary, verify_attempt)
                            if outcome == "accepted":
                                self._emit_planner_done(result, summary)
                                break
                            if outcome in ("stopped", "error"):
                                break
                            if outcome == "rejected":
                                rejected_frame = current
                                progress_since_rejection = False
                                last_rejection_from_planner_no_actions = True
                            if verify_attempt <= self.config.max_re_verifications:
                                loop_instruction = self._feedback_instruction(
                                    instruction, result.verification_reason,
                                    verify_attempt)
                                self._log_verify_retry(
                                    result, verify_attempt, loop_instruction)
                                verify_attempt += 1
                                steps = 0
                                last_desc = None
                                repeat_count = 0
                                pending.clear()
                                instant_eligible = False
                                continue
                            self._emit_unverified(result, verify_attempt)
                            break
                    # Chunk mode (DexterProvider.execute_chunk or config):
                    # execute the provider's whole returned chunk
                    # guard-checked per action before replanning;
                    # otherwise one step then re-perceive (default).
                    chunk_mode = (self.config.execute_chunk
                                  or getattr(self.provider, "execute_chunk", False))
                    run_list = list(actions) if chunk_mode else actions[:1]
                    pending.extend(run_list[1:])
                    action = run_list[0]
                action_source = str(getattr(action, "source", "") or "")
                if action_source.startswith("recipe:") and not recipe_event_sent:
                    recipe_event_sent = True
                    self._event(result, "recipe",
                                f"reused learned recipe {action_source.split(':', 1)[1]}")
                if action_source.startswith("routine:") and not routine_event_sent:
                    routine_event_sent = True
                    self._event(result, "routine",
                                f"replayed routine {action_source.split(':', 1)[1]}")
                if self._stop.is_set():
                    result.stopped_by = "stop"
                    self._event(result, "stopped", "stop requested")
                    break
                _clamp_coords(action, current.width, current.height)
                action_t0 = (time.perf_counter()
                             if _logging_active() else 0.0)
                action_reason = ""
                preempted = False
                repeat_hit = False
                backend_failed = False
                step_acted = False
                fail_reason = ""
                guide_refused = False
                dry_run_preview = False
                action_blocked = False
                action_denied = False
                stop_requested = False
                executed_now = False
                # Mode refusals/previews are decided BEFORE the safety
                # guard/confirmer: guide and dry-run must never prompt
                # approval or record a denied-risky event for an action
                # they would not send anyway.
                guide_refused = (
                    self.config.mode == "guide"
                    and action.kind not in _GUIDE_ALLOWED)
                dry_run_preview = (
                    not guide_refused
                    and self.config.mode == "dry-run"
                    and action.kind not in _DRY_RUN_ALLOWED)
                if guide_refused:
                    result.blocked.append(action.describe())
                    seen.append(action.describe())
                    action_blocked = True
                    action_reason = (
                        "Guide mode only points, draws and speaks; "
                        "no input was sent")
                    self._event(
                        result, "guide-refused",
                        "Guide mode only points, draws and speaks; no input was sent",
                        action)
                elif dry_run_preview:
                    result.would_execute.append(action.describe())
                    self.history.append(action.describe())
                    seen.append(action.describe())
                    action_reason = (
                        "would execute — dry-run mode sent no input")
                    self._event(
                        result, "dry-run",
                        "would execute — dry-run mode sent no input", action)
                    if action.kind not in _REPEAT_EXEMPT_KINDS:
                        sig = _repeat_signature(action)
                        if sig == last_desc:
                            repeat_count += 1
                        else:
                            last_desc = sig
                            repeat_count = 1
                        if (self.config.max_identical_repeats > 0
                                and repeat_count >= self.config.max_identical_repeats):
                            repeat_hit = True
                    if self.config.announce_actions and action.kind != "speak":
                        self._speak(result, "Would " + action.describe())
                else:
                    authorized = False
                    try:
                        self.guard.authorize(action)
                        authorized = True
                    except ActionBlocked as exc:
                        result.blocked.append(action.describe())
                        seen.append(action.describe())
                        action_blocked = True
                        action_reason = _safe_text_for_log(exc.reason)
                        self._event(result, "blocked", exc.reason, action)
                    except PermissionError as exc:
                        result.denied.append(action.describe())
                        seen.append(action.describe())
                        action_denied = True
                        action_reason = _safe_text_for_log(exc)
                        self._event(result, "denied-risky", str(exc), action)
                    if authorized:
                        # H1: stop may arrive while waiting for approval
                        # (e.g. a slow UI/CLI confirmer). Stop wins over
                        # executing or dispatching the approved action.
                        if self._stop.is_set():
                            result.stopped_by = "stop"
                            self._event(result, "stopped", "stop requested")
                            stop_requested = True
                        elif action.kind == "speak":
                            self._speak(result, str(action.args.get("text", "")))
                        elif action.kind in ("annotate", "overlay_text"):
                            self._dispatch_overlay(result, action)
                            self._event(result, "overlay", action.describe(), action)
                        elif action.kind == "overlay_style":
                            guidance = getattr(self, "guidance_overlay", None)
                            setter = getattr(
                                guidance if guidance is not None else self.overlay,
                                "set_style", None)
                            if setter is not None:
                                setter(bg=action.args.get("bg"),
                                       fg=action.args.get("fg"),
                                       font_size=action.args.get("font_size"))
                            self._event(result, "overlay", action.describe(), action)
                        else:
                            self._cursor_call_any(("on_action",), action)
                            self._await_cursor_flight()
                            try:
                                self.executor.execute(action)
                            except ActionPreempted:
                                # Backend action happened; pacing was cut
                                # short by a queued steer (F3 during-action).
                                preempted = True
                            except BackendUnavailable as exc:
                                # e.g. gtk-launch unknown app id: record and
                                # let the loop continue (model can recover).
                                backend_failed = True
                                fail_reason = str(exc)
                            except Exception as exc:
                                # Never crash the whole session on a bad
                                # action/backend error: record action-failed
                                # so the planner can recover on the next frame.
                                backend_failed = True
                                fail_reason = _safe_text_for_log(exc) or type(exc).__name__
                        if backend_failed:
                            fail_entry = (
                                f"FAILED: {action.describe()} — {fail_reason}")
                            action_reason = _safe_text_for_log(fail_reason)
                            self._event(result, "action-failed",
                                        fail_reason, action)
                            result.blocked.append(action.describe())
                            seen.append(fail_entry)
                            # Persist failure as a failure marker (providers
                            # separate FAILED entries from executed actions).
                            self.history.append(fail_entry)
                            action_blocked = True
                        elif not stop_requested:
                            # Only real desktop executor actions change
                            # the screen enough to warrant settle/request.
                            if action.kind not in _NON_DESKTOP_KINDS:
                                step_acted = True
                            self._record_executed(result, action)
                            self._mark_dry_run_preview(result, action)
                            if not dry_run_preview:
                                executed_actions.append(action)
                                result.executed_actions.append(action)
                            result.executed.append(action.describe())
                            self.history.append(action.describe())
                            seen.append(action.describe())
                            executed_now = True
                            # Any executed action (including overlays/speak)
                            # counts as progress for verification retries.
                            progress_since_rejection = True
                            # Repeat backstop: identical consecutive executions
                            # (a looping live model) stop deterministically
                            # instead of burning steps until max_steps/deadline.
                            if action.kind not in _REPEAT_EXEMPT_KINDS:
                                sig = _repeat_signature(action)
                                if sig == last_desc:
                                    repeat_count += 1
                                else:
                                    last_desc = sig
                                    repeat_count = 1
                                if (self.config.max_identical_repeats > 0
                                        and repeat_count >= self.config.max_identical_repeats):
                                    repeat_hit = True
                            if self.config.announce_actions and action.kind != "speak":
                                self._speak(result, action.describe())
                        if stop_requested:
                            action_reason = "stop requested"
                if _logging_active():
                    if guide_refused:
                        outcome = "guide-refused"
                    elif dry_run_preview:
                        outcome = "dry-run"
                    elif action_blocked:
                        outcome = ("action-failed"
                                   if backend_failed else "blocked")
                    elif action_denied:
                        outcome = "denied"
                    elif stop_requested:
                        outcome = "stopped"
                    elif executed_now:
                        outcome = "executed"
                        if preempted:
                            action_reason = "pacing preempted by steer"
                    else:
                        outcome = "noop"
                    self._log_action_outcome(
                        action, outcome, reason=action_reason,
                        duration_ms=(time.perf_counter() - action_t0)
                        * 1000.0,
                        step=steps,
                        extra={
                            "preempted": preempted,
                            "backend_failed": backend_failed,
                            "executed": executed_now,
                            "blocked": action_blocked,
                            "denied": action_denied,
                            "guide_refused": guide_refused,
                            "dry_run": dry_run_preview,
                            "stop_requested": stop_requested,
                        })
                if stop_requested:
                    break
                if (instant_action and pending
                        and (action_blocked or action_denied
                             or dry_run_preview)):
                    pending.clear()
                pump = getattr(self.overlay, "pump", None)
                if pump is not None:
                    try:
                        pump()
                    except Exception:
                        pass
                steps += 1
                if instant_action and not pending:
                    if dry_run_preview:
                        # Dry-run preview is not a completion claim.
                        break
                    if action_blocked:
                        result.stopped_by = "blocked"
                        break
                    if action_denied:
                        result.stopped_by = "denied"
                        break
                    if not executed_now:
                        break
                    summary = "instant command completed without a model call"
                    if self.config.verifier is None:
                        self._emit_planner_done(result, summary)
                        break
                    if self._steer_pending():
                        # Apply steering instead of verifying a completion
                        # claim the user just overrode.
                        continue
                    _settle = _completion_settle_seconds(
                        result.executed_actions)
                    current = self._fresh_verification_frame(
                        buffer, current, settle_s=_settle)
                    outcome = self._evaluate_completion_verification(
                        result, original_instruction, current, summary,
                        verify_attempt)
                    if outcome == "accepted":
                        self._emit_planner_done(result, summary)
                        break
                    if outcome in ("stopped", "error"):
                        break
                    if outcome == "rejected":
                        rejected_frame = current
                        progress_since_rejection = False
                        # The instant path keeps its existing retry semantics;
                        # only a retry after a planner no-action rejection may
                        # stop early on unchanged no-progress screens.
                        last_rejection_from_planner_no_actions = False
                    if verify_attempt <= self.config.max_re_verifications:
                        loop_instruction = self._feedback_instruction(
                            instruction, result.verification_reason,
                            verify_attempt)
                        self._log_verify_retry(
                            result, verify_attempt, loop_instruction)
                        verify_attempt += 1
                        steps = 0
                        last_desc = None
                        repeat_count = 0
                        pending.clear()
                        instant_eligible = False
                        continue
                    self._emit_unverified(result, verify_attempt)
                    break
                if repeat_hit:
                    result.stopped_by = "repeat-limit"
                    self._event(result, "repeat-limit",
                                f"stopped after {repeat_count} identical "
                                f"consecutive actions: {action.describe()}")
                    break
                if steps >= self.config.max_steps:
                    result.stopped_by = "max-steps"
                    self._event(result, "max-steps",
                                f"stopped after {steps} steps (completion not verified)")
                    break
                if pending:
                    # Chunk still executing: frames keep streaming in
                    # the producer thread; replan only when consumed.
                    continue
                if preempted:
                    # Pacing was cut by a steer: skip the frame wait and
                    # let the loop top apply it against the last frame.
                    continue
                # Chunked frame wait (F3 during-action): a steer or
                # stop arriving mid-wait breaks out immediately instead
                # of sleeping through the whole frame timeout.
                newer = None
                wait_deadline = time.monotonic() + self.config.frame_wait_timeout
                if not (self._stop.is_set() or self._steer_pending()):
                    # Fast path: a frame newer than the perceived one already
                    # arrived while the action ran — use it with no wait.
                    newer = buffer.get_newer_than(current.seq, timeout=0.0)
                if newer is None:
                    if not (self._stop.is_set() or self._steer_pending()):
                        # No newer frame yet: after a desktop action give the
                        # app a short bounded settle, then wake the producer
                        # for an early capture instead of waiting out the
                        # remaining 1/fps tick. Non-acting/blocked steps keep
                        # the normal cadence.
                        settle = (max(0.0, float(
                            self.config.post_action_settle_s or 0.0))
                            if step_acted else 0.0)
                        if settle:
                            settle_deadline = min(
                                wait_deadline, time.monotonic() + settle)
                            while time.monotonic() < settle_deadline:
                                if (self._stop.is_set()
                                        or self._steer_pending()):
                                    break
                                remaining = max(
                                    0.0, settle_deadline - time.monotonic())
                                newer = buffer.get_newer_than(
                                    current.seq,
                                    timeout=min(0.01, remaining))
                                if newer is not None:
                                    break
                        if (newer is None and step_acted
                                and not (self._stop.is_set()
                                         or self._steer_pending())):
                            requester = getattr(producer, "request_frame", None)
                            if callable(requester):
                                try:
                                    requester()
                                except Exception:
                                    pass
                    if newer is None:
                        while time.monotonic() < wait_deadline:
                            if self._stop.is_set() or self._steer_pending():
                                break
                            newer = buffer.get_newer_than(
                                current.seq,
                                timeout=min(
                                    0.02,
                                    max(0.0,
                                        wait_deadline - time.monotonic())))
                            if newer is not None:
                                break
                if (newer is None and not self._stop.is_set()
                        and not self._steer_pending()):
                    newer = buffer.get_latest(timeout=0.1)
                if newer is None:
                    if self._stop.is_set() or self._steer_pending():
                        continue
                    result.stopped_by = "no-frame"
                    self._event(result, "error", "frame stream ended")
                    break
                current = newer
                _remember_recent(recent, current)
                self._event(result, "perceived",
                            f"frame seq={current.seq} source={current.source}")
                if self.config.retain_frames:  # explicit opt-in only
                    out = self.config.output_dir
                    out.mkdir(parents=True, exist_ok=True)
                    (out / f"frame-{current.seq:06d}.png").write_bytes(frame_png(current))
            return result
        finally:
            self._release_input()
            producer.stop()
            producer.join(timeout=2)
            result.frames_produced = buffer.produced
            result.frames_consumed = buffer.consumed
            self.usage_used_s += time.monotonic() - start_t
            self.conversation.append(
                f"agent: executed={len(result.executed)} "
                f"stopped_by={result.stopped_by or '-'}")
            if self.state == "running":
                self._set_state("idle")
            try:
                self._record_recipe_outcome(result, original_instruction,
                                            executed_actions)
            except Exception:
                pass
            self._log_result_summary(
                result, time.monotonic() - start_t, input_mode=input_mode)
            self._cursor_finish_result(result)
