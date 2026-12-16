"""Agent session: continuous perception → guarded actions.

Ties together the frame stream (F1), planner provider, safety guard
(F10/F11), input executor with cursor speed (F8), overlay + speech
(F5/F6), instant stop incl. Esc-Esc (F7), user takeover (F9) and the
no-retention privacy default (F12: frames/audio are never written
unless ``retain_frames`` is explicitly opted into).
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .actions import Action
from .frames import BackendUnavailable, FrameProducer, LatestFrameBuffer, frame_png
from .safety import ActionBlocked, SafetyGuard
from .input_backends import ActionExecutor, ActionPreempted

# Actions allowed in guide mode (never touch the desktop) and actions that
# are still shown live in dry-run because they only draw/speak.
_GUIDE_ALLOWED = {"annotate", "overlay_text", "overlay_style", "speak"}
_DRY_RUN_ALLOWED = {"annotate", "overlay_text", "overlay_style", "speak"}


@dataclass
class Event:
    kind: str
    text: str = ""
    action: str = ""
    args: dict | None = None
    ts: float = field(default_factory=time.monotonic)


@dataclass
class SessionResult:
    instruction: str
    input_mode: str = "text"
    planned: int = 0
    executed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)
    would_execute: list[str] = field(default_factory=list)  # dry-run preview
    stopped_by: str | None = None   # None | "stop" | "takeover" | "no-frame"
    steered: list[str] = field(default_factory=list)  # mid-task steering texts applied
    frames_produced: int = 0
    frames_consumed: int = 0
    events: list[Event] = field(default_factory=list)


@dataclass
class SessionConfig:
    fps: float = 5.0
    cursor_speed: float = 1.0
    retain_frames: bool = False          # OFF by default (privacy, F12)
    output_dir: Path = Path("frames")
    takeover_pause_timeout: float | None = None  # None = wait until resumed
    max_steps: int = 25                 # planner steps per instruction
    frame_wait_timeout: float = 0.5     # max wait for the feed to advance per step
    max_seconds: float | None = None    # per-instruction wall-clock budget
    usage_limit_s: float | None = None  # cumulative session budget (F13 local analogue)
    max_steers: int = 10             # mid-task steering segments per instruction (F3)
    interruptible_plans: bool = True  # run plans on the chunked-join thread so steers can abandon them (F3)
    max_identical_repeats: int = 3   # stop after N identical consecutive executions (loop backstop); <=0 disables
    execute_chunk: bool = False      # execute full provider chunks per plan (Dexter auto-enables)
    provider_timeout_s: float | None = None  # per-plan-call hang budget
    stream_frames: int = 8               # recent frames sent to plan_stream providers (F1)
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
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._esc = EscEscDetector()
        self._expected_pointer = None
        self.state = "idle"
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

    def queue_steer(self, text: str) -> int:
        """Queue a mid-task steering instruction; it takes effect
        between steps of the currently running instruction (or at the
        start of the next one). Returns the pending steer count."""
        text = (text or "").strip()
        if text:
            self._steer_queue.append(text)
        return len(self._steer_queue)

    def _next_steer(self) -> str | None:
        if self.steer_inbox is not None:
            try:
                line = self.steer_inbox.get_nowait()
            except Exception:
                line = None
            if line and str(line).strip():
                return str(line).strip()
        if self._steer_queue:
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

    # -- control surface (stop button / shortcut / Esc-Esc / REPL) -----
    def stop(self) -> None:
        # Explicit stop also ends persistent listening (the pill
        # stays up only until the user stops it, stops the session,
        # or closes — never merely because a step finished).
        self.listening_active = False
        self._set_listening(None)
        self._stop.set()
        self._resume.set()
        self.state = "stopped"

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
            self.state = "idle"
        else:
            self.stop()

    def resume(self) -> None:
        if hasattr(self.input_backend, "user_moved"):
            self.input_backend.user_moved = False
        self._expected_pointer = self._safe_pointer()
        self._stop.clear()
        self._resume.set()
        if self.state == "paused-by-user":
            self.state = "running"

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
        listener = getattr(self, "event_listener", None)
        if callable(listener):
            try:
                listener(ev)
            except Exception:
                pass
        return ev

    def set_mode(self, mode: str) -> str:
        """Switch control mode while idle: drive | dry-run | guide."""
        if mode not in ("drive", "dry-run", "guide"):
            raise ValueError(f"unknown mode: {mode!r} "
                             "(expected drive, dry-run or guide)")
        self.config.mode = mode
        return mode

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

        def apply(p, depth=0):
            if p is None or depth > 6:
                return
            try:
                p.mode_hint = hint
            except Exception:
                pass
            for attr in ("llm", "realtime"):
                apply(getattr(p, attr, None), depth + 1)
            for sub in getattr(p, "providers", None) or []:
                apply(sub, depth + 1)

        apply(self.provider)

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
        """Returns 'stop'/'takeover' if the instruction must abort, else None."""
        self.state = "paused-by-user"
        self._event(result, "takeover",
                    "user took control of the pointer; agent paused (user input wins)")
        self._resume.clear()
        deadline = None if self.config.takeover_pause_timeout is None \
            else time.monotonic() + self.config.takeover_pause_timeout
        while not self._resume.is_set() and not self._stop.is_set():
            if deadline is not None and time.monotonic() > deadline:
                return "takeover"
            time.sleep(0.02)
        return "stop" if self._stop.is_set() else None

    def _dispatch_overlay(self, result: SessionResult, action: Action) -> None:
        ov = self.overlay
        if ov is None:
            return
        a = action.args
        if action.kind == "annotate":
            ov.annotate(int(a.get("x", 0)), int(a.get("y", 0)),
                        int(a.get("radius", 28)), str(a.get("label", "")))
        elif action.kind == "overlay_text":
            ov.show_text(str(a.get("text", "")))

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

        def target():
            try:
                box.put(("ok", _call()))
            except Exception as exc:  # forwarded to the caller thread
                box.put(("err", exc))

        t = threading.Thread(target=target, daemon=True,
                             name="openskydive-plan")
        t.start()
        status = self._join_plan_thread(t, timeout)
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
        "done" when the thread finished, "steered" when a queued steer
        abandons it (late result dropped; daemon thread), or "alive"
        when the timeout expired first. Without a timeout, chunks
        forever until done/steered — same hang semantics as a direct
        synchronous call, minus the uninterruptibility."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while t.is_alive():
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

    def run_audio_instruction(self, chunks, input_mode: str = "voice-audio") -> SessionResult:
        """One audio-driven step: plan from audio chunks against the
        current frame via provider.plan_from_audio(), execute the
        first returned action through the same guard/executor path
        as the text loop, then stop (caller re-invokes per segment).
        Audio itself is never recorded in events (privacy)."""
        result = SessionResult(instruction="<audio>", input_mode=input_mode)
        self._steer_applied = 0
        self.state = "running"
        self._sync_provider_mode_hint()
        self._event(result, "instruction", "<audio>")
        self._event(result, "input_mode", input_mode)
        self._set_listening(0.0)
        try:
            return self._run_audio_instruction_body(result, chunks, input_mode)
        finally:
            # Persistent listening survives the step boundary (the
            # pill stays until explicitly stopped); a plain one-shot
            # audio step clears the level as before. stop() /
            # stop_listening() during the step clear `listening_active`
            # first, so their clear wins here too.
            if self.listening_active:
                self._set_listening(0.0)
            else:
                self._set_listening(None)

    def _run_audio_instruction_body(self, result, chunks, input_mode: str = "voice-audio") -> SessionResult:
        try:
            frame = self.frame_source.grab(0)
        except Exception as exc:
            result.stopped_by = "no-frame"
            self._event(result, "error", f"no frame received ({exc})")
            self.state = "idle"
            return result
        self._event(result, "perceived",
                    f"frame seq={frame.seq} source={frame.source}")
        plan_from_audio = getattr(self.provider, "plan_from_audio", None)
        if plan_from_audio is None:
            result.stopped_by = "stop"
            self._event(result, "provider-error",
                        "provider has no plan_from_audio()")
            self.state = "idle"
            return result
        # Interruptible like text plans (F3): on the chunked-join
        # thread path whenever interruptible_plans is on or a provider
        # timeout is configured; a queued steer abandons the slow
        # audio plan (its actions never execute). Opt-out (and no
        # timeout) keeps the legacy direct synchronous call.
        timeout = self.config.provider_timeout_s
        if timeout is None and not self.config.interruptible_plans:
            try:
                actions = plan_from_audio(chunks, frame, list(self.history))
            except Exception as exc:
                result.stopped_by = "stop"
                self._event(result, "provider-error", str(exc))
                self.state = "idle"
                return result
        else:
            box: queue.Queue = queue.Queue(maxsize=1)

            def _audio_target():
                try:
                    box.put(("ok", plan_from_audio(
                        chunks, frame, list(self.history))))
                except Exception as exc:
                    box.put(("err", exc))

            t = threading.Thread(target=_audio_target, daemon=True,
                                 name="openskydive-plan-audio")
            t.start()
            status = self._join_plan_thread(t, timeout)
            if status == "steered":
                result.stopped_by = "steered"
                self._event(result, "steered",
                            "audio plan abandoned by queued steer")
                self.state = "idle"
                return result
            if status == "alive":
                result.stopped_by = "provider-timeout"
                self._event(result, "provider-timeout",
                            f"audio plan exceeded {timeout}s")
                self.state = "idle"
                return result
            kind, val = box.get_nowait()
            if kind == "err":
                result.stopped_by = "stop"
                self._event(result, "provider-error", str(val))
                self.state = "idle"
                return result
            actions = val
        result.planned = len(actions)
        if not actions:
            self._event(result, "planner-done",
                        "provider returned no actions for audio")
            self.state = "idle"
            return result
        action = actions[0]
        try:
            self.guard.authorize(action)
        except ActionBlocked as exc:
            result.blocked.append(action.describe())
            self._event(result, "blocked", exc.reason, action)
            self.state = "idle"
            return result
        except PermissionError as exc:
            result.denied.append(action.describe())
            self._event(result, "denied-risky", str(exc), action)
            self.state = "idle"
            return result
        if (self.config.mode == "guide"
                and action.kind not in _GUIDE_ALLOWED):
            result.blocked.append(action.describe())
            self._event(result, "guide-refused",
                        "Guide mode only points, draws and speaks; no input was sent",
                        action)
            self.state = "idle"
            return result
        if (self.config.mode == "dry-run"
                and action.kind not in _DRY_RUN_ALLOWED):
            result.would_execute.append(action.describe())
            self.history.append(action.describe())
            self._event(result, "dry-run",
                        "would execute — dry-run mode sent no input", action)
            self.state = "idle"
            return result
        if action.kind == "speak":
            self._speak(result, str(action.args.get("text", "")))
        elif action.kind in ("annotate", "overlay_text"):
            self._dispatch_overlay(result, action)
            self._event(result, "overlay", action.describe(), action)
        elif action.kind == "overlay_style":
            setter = getattr(self.overlay, "set_style", None)
            if setter is not None:
                setter(bg=action.args.get("bg"),
                       fg=action.args.get("fg"),
                       font_size=action.args.get("font_size"))
            self._event(result, "overlay", action.describe(), action)
        else:
            try:
                self.executor.execute(action)
            except ActionPreempted:
                pass  # pacing cut short by a steer; action happened
            except BackendUnavailable as exc:
                result.blocked.append(action.describe())
                self._event(result, "action-failed", str(exc), action)
                self.state = "idle"
                return result
            self._expected_pointer = self._safe_pointer()
            risk, _reasons = self.guard.score(action)
            ev_text = f"risk={risk}"
            if action.kind in ("type", "key"):
                ml = self.guard.ml_risk(str(action.args.get("text", "")))
                ev_text += f" ml={ml:.2f}"
            self._event(result, "executed", ev_text, action)
        result.executed.append(action.describe())
        self.history.append(action.describe())
        if self.config.announce_actions and action.kind != "speak":
            self._speak(result, action.describe())
        self.state = "idle"
        return result

    def run_instruction(self, instruction: str, input_mode: str = "text") -> SessionResult:
        """Run an instruction; marks app activity so the idle unload
        timer never fires while work is in progress."""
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

    def _run_instruction_impl(self, instruction: str,
                              input_mode: str = "text") -> SessionResult:
        result = SessionResult(instruction=instruction, input_mode=input_mode)
        start_t = time.monotonic()
        self._steer_applied = 0
        self.state = "running"
        self._sync_provider_mode_hint()
        self._expected_pointer = self._safe_pointer()
        self._event(result, "instruction", instruction)
        self._event(result, "input_mode", input_mode)
        self.conversation.append(f"user: {instruction}")

        buffer = LatestFrameBuffer()
        producer = FrameProducer(self.frame_source, buffer, self.config.fps)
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
                        self._steer_applied += 1
                        result.steered.append(nxt)
                        self.conversation.append(f"user: {nxt}")
                        seen.append(f"user: {nxt}")
                        self._event(result, "steer", nxt)
                        steps = 0
                        last_desc = None
                        repeat_count = 0
                        pending.clear()  # stale chunk actions must not fire
                if self._takeover_detected():
                    abort = self._wait_out_takeover(result)
                    if abort:
                        result.stopped_by = abort
                        break
                    self.state = "running"
                instant_action = False
                if pending:
                    # Gesture chunk still executing (Dexter-style):
                    # no replan until the chunk is consumed.
                    action = pending.popleft()
                else:
                    instant_hit = None
                    if steps == 0 and self.config.instant_commands:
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
                    else:
                        try:
                            self._sync_provider_pointer(current)
                            actions, timed_out, terr = self._plan_with_timeout(
                                instruction, current, list(seen), frames=list(recent))
                        except Exception as exc:
                            result.stopped_by = "stop"
                            self._event(result, "provider-error", str(exc))
                            break
                        if timed_out:
                            if terr == "steered":
                                # In-flight plan abandoned for a queued steer;
                                # loop top applies it and replans.
                                continue
                            result.stopped_by = "provider-timeout"
                            self._event(result, "provider-timeout", terr or "")
                            break
                        result.planned += len(actions)
                        if not actions:
                            self._event(result, "planner-done",
                                        "planner returned no further actions")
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
                _clamp_coords(action, current.width, current.height)
                preempted = False
                repeat_hit = False
                backend_failed = False
                fail_reason = ""
                try:
                    self.guard.authorize(action)
                except ActionBlocked as exc:
                    result.blocked.append(action.describe())
                    seen.append(action.describe())
                    self._event(result, "blocked", exc.reason, action)
                except PermissionError as exc:
                    result.denied.append(action.describe())
                    seen.append(action.describe())
                    self._event(result, "denied-risky", str(exc), action)
                else:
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
                        self._event(
                            result, "guide-refused",
                            "Guide mode only points, draws and speaks; no input was sent",
                            action)
                    elif dry_run_preview:
                        result.would_execute.append(action.describe())
                        self.history.append(action.describe())
                        seen.append(action.describe())
                        self._event(
                            result, "dry-run",
                            "would execute — dry-run mode sent no input", action)
                        if action.describe() == last_desc:
                            repeat_count += 1
                        else:
                            last_desc = action.describe()
                            repeat_count = 1
                        if (self.config.max_identical_repeats > 0
                                and repeat_count >= self.config.max_identical_repeats):
                            repeat_hit = True
                        if self.config.announce_actions and action.kind != "speak":
                            self._speak(result, "Would " + action.describe())
                    else:
                        if action.kind == "speak":
                            self._speak(result, str(action.args.get("text", "")))
                        elif action.kind in ("annotate", "overlay_text"):
                            self._dispatch_overlay(result, action)
                            self._event(result, "overlay", action.describe(), action)
                        elif action.kind == "overlay_style":
                            setter = getattr(self.overlay, "set_style", None)
                            if setter is not None:
                                setter(bg=action.args.get("bg"),
                                       fg=action.args.get("fg"),
                                       font_size=action.args.get("font_size"))
                            self._event(result, "overlay", action.describe(), action)
                        else:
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
                            if backend_failed:
                                self._event(result, "action-failed",
                                            fail_reason, action)
                            else:
                                self._expected_pointer = self._safe_pointer()
                                risk, _reasons = self.guard.score(action)
                                ev_text = f"risk={risk}"
                                if action.kind in ("type", "key"):
                                    ml = self.guard.ml_risk(
                                        str(action.args.get("text", "")))
                                    ev_text += f" ml={ml:.2f}"
                                self._event(result, "executed", ev_text, action)
                                if action.kind == "scroll":
                                    self._last_scroll = (
                                        time.monotonic(),
                                        str(action.args.get("direction", "down")),
                                        int(action.args.get("amount", 3) or 3))
                        if backend_failed:
                            result.blocked.append(action.describe())
                            seen.append(action.describe())
                        else:
                            result.executed.append(action.describe())
                            self.history.append(action.describe())
                            seen.append(action.describe())
                            # Repeat backstop: identical consecutive executions
                            # (a looping live model) stop deterministically
                            # instead of burning steps until max_steps/deadline.
                            if action.describe() == last_desc:
                                repeat_count += 1
                            else:
                                last_desc = action.describe()
                                repeat_count = 1
                            if (self.config.max_identical_repeats > 0
                                    and repeat_count >= self.config.max_identical_repeats):
                                repeat_hit = True
                            if self.config.announce_actions and action.kind != "speak":
                                self._speak(result, action.describe())
                pump = getattr(self.overlay, "pump", None)
                if pump is not None:
                    try:
                        pump()
                    except Exception:
                        pass
                steps += 1
                if instant_action and not pending:
                    self._event(result, "planner-done",
                                "instant command completed without a model call")
                    break
                if repeat_hit:
                    result.stopped_by = "repeat-limit"
                    self._event(result, "repeat-limit",
                                f"stopped after {repeat_count} identical "
                                f"consecutive actions: {last_desc}")
                    break
                if steps >= self.config.max_steps:
                    self._event(result, "max-steps", f"stopped after {steps} steps")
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
                while time.monotonic() < wait_deadline:
                    if self._stop.is_set() or self._steer_pending():
                        break
                    newer = buffer.get_newer_than(
                        current.seq,
                        timeout=min(0.02, max(0.0, wait_deadline - time.monotonic())))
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
                recent.append(current)
                self._event(result, "perceived",
                            f"frame seq={current.seq} source={current.source}")
                if self.config.retain_frames:  # explicit opt-in only
                    out = self.config.output_dir
                    out.mkdir(parents=True, exist_ok=True)
                    (out / f"frame-{current.seq:06d}.png").write_bytes(frame_png(current))
            return result
        finally:
            producer.stop()
            producer.join(timeout=2)
            result.frames_produced = buffer.produced
            result.frames_consumed = buffer.consumed
            self.usage_used_s += time.monotonic() - start_t
            self.conversation.append(
                f"agent: executed={len(result.executed)} "
                f"stopped_by={result.stopped_by or '-'}")
            if self.state == "running":
                self.state = "idle"
