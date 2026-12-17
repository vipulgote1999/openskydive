"""Tk control window — the GUI entry point (launch-parity analogue).

Skydive starts from a ChatGPT sidebar icon / Dock icon with a keyboard
shortcut. OpenSkydive's credential-free equivalent: `openskydive --gui`
opens this small control window (instruction entry, Run/Stop, cursor
speed) wired to a real AgentSession, complementing the .desktop entry
and Ctrl+Shift+O toggle. Session work runs on a worker thread so the
Tk mainloop stays responsive; status is polled via after() (Tk objects
are only touched from the main thread).

The session-facing logic lives in GuiController (no tkinter import), so
it is unit-testable headless; ControlWindow is the thin Tk shell,
live-tested under Xvfb (tests/test_live_x11.py, gated on tkinter).
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
import traceback

from . import logging_utils as _logging_utils
from .frames import BackendUnavailable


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


def _safe_log_text(value) -> str:
    try:
        return _logging_utils.redact(str(value))
    except Exception:
        return "<unprintable>"


def _log_ui(event: str, data: dict | None = None, *,
            level: int = logging.INFO, component: str = "gui") -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "ui", event, data or {}, level=level, component=component)
    except Exception:
        pass


def _log_ui_exception(event: str, exc: BaseException, *,
                      component: str = "gui", **fields) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_exception(
            component, exc, event=event, **fields)
    except Exception:
        pass


def _text_fields(text, key: str = "text") -> dict:
    try:
        length = len(text or "")
    except Exception:
        length = 0
    fields = {f"{key}_chars": length}
    if _bodies_enabled():
        fields[key] = text
    return fields


def _provider_log_meta(provider) -> dict:
    try:
        name = str(getattr(provider, "name", "") or
                   (type(provider).__name__ if provider is not None else ""))
    except Exception:
        name = ""
    try:
        model = getattr(provider, "model", None)
    except Exception:
        model = None
    return {
        "provider": name,
        "is_mock": bool(provider_is_mock(provider)),
        "model": str(model) if isinstance(model, str) else None,
    }


def parse_speed(value) -> float:
    """Parse a cursor-speed value, clamped to the session's 0.1–10 range."""
    try:
        speed = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid cursor speed: {value!r}") from exc
    if not math.isfinite(speed):
        raise ValueError(f"invalid cursor speed: {value!r}")
    return max(0.1, min(10.0, speed))


MOCK_BLOCKED_ERROR = (
    "No real planner configured. Open Settings and add an OpenCode Go API "
    "key (default: DeepSeek V4.1 Flash 1214) or configure Dexter / an "
    "OpenAI-compatible backend."
)


def provider_is_mock(provider) -> bool:
    if provider is None:
        return False
    try:
        name = str(getattr(provider, "name", "") or "").lower()
    except Exception:
        name = ""
    if name == "mock":
        return True
    if bool(getattr(provider, "is_mock", False)
            or getattr(provider, "demo", False)):
        return True
    if name in ("planned-hybrid", "hybrid", "fallback"):
        children = []
        for attr in ("llm", "realtime"):
            child = getattr(provider, attr, None)
            if child is not None:
                children.append(child)
        children.extend(getattr(provider, "providers", None) or [])
        if children:
            return all(
                str(getattr(child, "name", "") or "").lower() == "mock"
                for child in children)
    return False


def mock_explicitly_allowed(session) -> bool:
    if getattr(session, "allow_mock", False) or getattr(
            session, "mock_explicit", False):
        return True
    env = os.environ.get("OPENSKYDIVE_ALLOW_MOCK", "").strip().lower()
    if env in ("1", "true", "on", "yes"):
        return True
    try:
        return bool(getattr(session, "config", None)
                    and getattr(session.config, "allow_mock", False))
    except Exception:
        return False


def session_mock_blocked(session) -> bool:
    provider = getattr(session, "provider", None)
    return provider_is_mock(provider) and not mock_explicitly_allowed(session)


class GuiController:
    """Headless logic behind ControlWindow: submit/stop/speed against
    any session-like object (run_instruction/stop/set_cursor_speed)."""

    def __init__(self, session):
        self.session = session
        self.running = False
        self.last_result = None
        self._pending: tuple[str, str] | None = None
        _log_ui("controller_init", {
            "session_type": type(session).__name__ if session is not None else None,
            **_provider_log_meta(getattr(session, "provider", None)),
            "allow_mock": mock_explicitly_allowed(session) if session is not None else False,
        }, level=logging.DEBUG)

    def submit(self, text, input_mode: str = "text") -> bool:
        """Queue an instruction. False when empty or already running."""
        text = (text or "").strip()
        if not text or self.running:
            _log_ui("submit_rejected", {
                "reason": "empty" if not text else "running",
                "input_mode": input_mode,
                **_text_fields(text),
            }, level=logging.DEBUG)
            return False
        if session_mock_blocked(self.session):
            self.last_error = MOCK_BLOCKED_ERROR
            self.last_result = f"error: {MOCK_BLOCKED_ERROR}"
            _log_ui("submit_rejected", {
                "reason": "mock_blocked",
                "mock_blocked": True,
                "input_mode": input_mode,
                "error": MOCK_BLOCKED_ERROR,
                "allow_mock": mock_explicitly_allowed(self.session),
                **_provider_log_meta(getattr(self.session, "provider", None)),
                **_text_fields(text),
            }, level=logging.WARNING)
            return False
        self.last_error = None
        mode = input_mode if input_mode in ("text", "voice", "voice-audio",
                                            "voice-partial") else "text"
        self._pending = (text, mode)
        self.running = True
        _log_ui("submit", {
            "input_mode": mode,
            "status": "queued",
            **_text_fields(text),
        })
        return True

    def _execute(self, text: str, input_mode: str = "text") -> None:
        started = time.perf_counter()
        _log_ui("run_start", {
            "input_mode": input_mode,
            **_text_fields(text),
        }, level=logging.DEBUG)
        try:
            try:
                self.last_result = self.session.run_instruction(
                    text, input_mode=input_mode)
            except TypeError:
                # Legacy session-like objects may accept only the text.
                self.last_result = self.session.run_instruction(text)
        except Exception as exc:  # surfaced in the status line, never crashes the GUI
            self.last_result = f"error: {exc}"
            _log_ui_exception("worker_exception", exc,
                              input_mode=input_mode)
        finally:
            try:
                _log_result(text, self.last_result)
            except Exception:
                pass
            _log_ui("run_finished", {
                "input_mode": input_mode,
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "has_error": isinstance(self.last_result, str) and
                str(self.last_result).startswith("error:"),
            }, level=logging.DEBUG)
            self.running = False

    def start_worker(self) -> bool:
        """Run the pending instruction on a daemon worker thread."""
        if self._pending is None:
            return False
        text, mode = self._pending
        self._pending = None
        _log_ui("worker_start", {
            "input_mode": mode,
            "thread": "openskydive-gui-run",
        }, level=logging.DEBUG)
        threading.Thread(target=self._execute, args=(text, mode),
                         daemon=True, name="openskydive-gui-run").start()
        return True

    def pump(self) -> bool:
        """Execute the pending instruction synchronously (test seam)."""
        if self._pending is None:
            return False
        text, mode = self._pending
        self._pending = None
        _log_ui("pump", {"input_mode": mode}, level=logging.DEBUG)
        self._execute(text, mode)
        return True

    def stop(self) -> None:
        try:
            self.session.stop()
        except Exception as exc:
            _log_ui_exception("stop_error", exc)
            raise
        _log_ui("stop", {"source": "controller", "status": "ok"})

    def set_speed(self, value) -> float:
        try:
            speed = parse_speed(value)
        except Exception as exc:
            _log_ui("speed_rejected", {
                "value": _safe_log_text(value),
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
            }, level=logging.WARNING)
            raise
        try:
            self.session.set_cursor_speed(speed)
        except Exception as exc:
            _log_ui_exception("speed_error", exc, speed=speed)
            raise
        _log_ui("speed", {"speed": speed})
        return speed


def _error_detail(result) -> str | None:
    """First failure-ish event text from a SessionResult (provider
    errors, backend failures, no-frame, deadline), for the summary."""
    for ev in getattr(result, "events", None) or []:
        kind = getattr(ev, "kind", "")
        if kind in ("provider-error", "action-failed", "no-frame",
                    "error", "deadline", "provider-timeout",
                    "usage-limit", "repeat-limit", "verify-error"):
            detail = getattr(ev, "text", "") or getattr(ev, "detail", "")
            text = str(detail).strip()
            return f"{kind}: {text[:48]}" if text else str(kind)
    return None


_FAILURE_EVENT_KINDS = frozenset({
    "action-failed", "blocked", "denied-risky", "guide-refused",
    "provider-error", "error", "no-frame", "deadline", "repeat-limit",
    "usage-limit", "provider-timeout",
})


def result_completion_failed(result) -> bool:
    """True for a finished result that ran zero actions and failed/blocked.

    Stops (stop/takeover/unverified/...) are reported separately; this is
    specifically the misleading planner-done-after-failure case, e.g. an
    action-failed event followed by planner-done with nothing executed.
    """
    if isinstance(result, str) or result is None:
        return False
    executed = getattr(result, "executed", None)
    if executed is None or executed:
        return False
    if getattr(result, "stopped_by", None):
        return False
    if getattr(result, "would_execute", None):
        return False
    denied = getattr(result, "denied", None) or []
    blocked = getattr(result, "blocked", None) or []
    if denied or blocked:
        return True
    for ev in getattr(result, "events", None) or []:
        kind = ev.get("kind") if isinstance(ev, dict) else getattr(ev, "kind", "")
        if kind in _FAILURE_EVENT_KINDS:
            return True
    return False


def _result_summary(result, *, demo_mock: bool = False) -> str:
    # Honest summary: never report a bare "Done" when nothing ran.
    # Surfaces stop reason, denied/blocked counts and the first
    # error event so a "Done (0 executed)" is explainable in the UI.
    if isinstance(result, str):
        return result[:120]
    executed = getattr(result, "executed", None)
    if executed is None:
        return f"Done: {result}"[:80]
    parts = [f"{len(executed)} executed"]
    denied = getattr(result, "denied", None) or []
    blocked = getattr(result, "blocked", None) or []
    would = getattr(result, "would_execute", None) or []
    if denied:
        parts.append(f"{len(denied)} denied")
    if blocked:
        parts.append(f"{len(blocked)} blocked")
    if would:
        parts.append(f"{len(would)} dry-run")
    stopped = getattr(result, "stopped_by", None)
    verified = getattr(result, "verified", None)
    reason = getattr(result, "verification_reason", None)
    reason = str(reason).strip() if reason else ""
    if stopped:
        if stopped == "unverified":
            parts.append("stopped: unverified"
                         + (f": {reason}" if reason else ""))
        else:
            parts.append(f"stopped: {stopped}")
    if verified is True:
        parts.append("verified" + (f": {reason}" if reason else ""))
    elif verified is False and stopped != "unverified":
        parts.append("unverified" + (f": {reason}" if reason else ""))
    if not executed and not denied and not blocked:
        err = _error_detail(result)
        if err:
            parts.append(err)
    if result_completion_failed(result):
        err = _error_detail(result)
        if err and err not in parts:
            parts.append(err)
        prefix = "Blocked" if (blocked or "guide-refused" in str(err or "")) \
            else "Not completed"
        if demo_mock:
            return (f"Demo/mock planner — not verified · "
                    f"{prefix} ({' · '.join(parts)})")
        return f"{prefix} ({' · '.join(parts)})"
    events = getattr(result, "events", None) or []
    has_verify_error = any(
        (ev.get("kind") if isinstance(ev, dict) else getattr(ev, "kind", ""))
        == "verify-error"
        for ev in events
    )
    if stopped == "unverified" or verified is False or has_verify_error:
        if not executed and not denied and not blocked:
            err = _error_detail(result)
            if err and err not in parts:
                parts.append(err)
        prefix = "Verification failed" if has_verify_error else "Not verified"
        if demo_mock:
            return (f"Demo/mock planner — not verified · "
                    f"{prefix} ({' · '.join(parts)})")
        return f"{prefix} ({' · '.join(parts)})"
    if stopped:
        # Any other stop (user stop, takeover/pause, deadline, max-steps,
        # repeat-limit, provider timeout...) is not a completed task.
        if not executed and not denied and not blocked:
            err = _error_detail(result)
            if err and err not in parts:
                parts.append(err)
        if stopped == "takeover":
            prefix = "Paused"
        elif stopped == "stop":
            prefix = "Stopped"
        else:
            prefix = "Not completed"
        if demo_mock:
            return (f"Demo/mock planner — not verified · "
                    f"{prefix} ({' · '.join(parts)})")
        return f"{prefix} ({' · '.join(parts)})"
    if demo_mock:
        return (f"Demo/mock planner — not verified · "
                f"Simulated ({' · '.join(parts)})")
    return f"Done ({' · '.join(parts)})"


def _log_result(instruction: str, result) -> None:
    """Append one diagnostic line per GUI run to stdout (the launcher
    redirects stdout to app.log) with the full outcome, and emit the same
    outcome as a structured ``ui``/``result`` log record."""
    if isinstance(result, str):
        print(f"[gui] {instruction!r} -> {result}", flush=True)
        try:
            if _logging_active():
                bodies = _bodies_enabled()
                data = {
                    "result_type": "string",
                    "status": "error",
                    "error": (_safe_log_text(result) if bodies else None),
                    "instruction_chars": len(instruction or ""),
                    "result_chars": len(result),
                }
                if bodies:
                    data["instruction"] = instruction
                    data["result"] = result
                _logging_utils.log_event("ui", "result", data,
                                         level=logging.INFO, component="gui")
        except Exception:
            pass
        return
    events = [f"{getattr(e, 'kind', '')}:{getattr(e, 'text', '')}"
              for e in (getattr(result, "events", None) or [])
              if getattr(e, "kind", "") in
              ("provider-error", "action-failed", "error", "deadline",
               "provider-timeout", "repeat-limit", "usage-limit",
               "no-frame", "planner-done", "blocked", "denied-risky",
               "verify", "verify-error", "unverified")]
    print(f"[gui] {instruction!r} -> "
          f"executed={getattr(result, 'executed', None)} "
          f"denied={getattr(result, 'denied', None)} "
          f"blocked={getattr(result, 'blocked', None)} "
          f"stopped_by={getattr(result, 'stopped_by', None)} "
          f"events={events}", flush=True)
    try:
        if _logging_active():
            executed = list(getattr(result, "executed", None) or [])
            denied = list(getattr(result, "denied", None) or [])
            blocked = list(getattr(result, "blocked", None) or [])
            would_execute = list(
                getattr(result, "would_execute", None) or [])
            stopped_by = getattr(result, "stopped_by", None)
            verified = getattr(result, "verified", None)
            reason = getattr(result, "verification_reason", None)
            bodies = _bodies_enabled()
            data = {
                "result_type": type(result).__name__,
                "status": "ok",
                "instruction_chars": len(instruction or ""),
                "executed": executed if bodies else len(executed),
                "denied": denied if bodies else len(denied),
                "blocked": blocked if bodies else len(blocked),
                "would_execute": (would_execute if bodies
                                  else len(would_execute)),
                "executed_count": len(executed),
                "denied_count": len(denied),
                "blocked_count": len(blocked),
                "stopped_by": stopped_by,
                "verified": verified,
                "verification_reason": (
                    _safe_log_text(reason) if reason is not None else None),
                "summary": _safe_log_text(_result_summary(result)),
                "completion_failed": bool(result_completion_failed(result)),
                "events": events if bodies else [
                    getattr(e, "kind", "") for e in
                    (getattr(result, "events", None) or [])
                    if getattr(e, "kind", "") in
                    ("provider-error", "action-failed", "error", "deadline",
                     "provider-timeout", "repeat-limit", "usage-limit",
                     "no-frame", "planner-done", "blocked", "denied-risky",
                     "verify", "verify-error", "unverified")],
                "event_count": len(getattr(result, "events", None) or []),
            }
            if bodies:
                data["instruction"] = instruction
            _logging_utils.log_event("ui", "result", data,
                                     level=logging.INFO, component="gui")
    except Exception:
        pass


def _make_root(tk, parent=None):
    """Hosting seam: with a host `parent` widget, build a Toplevel
    inside the host's Tk root (host owns the mainloop — the in-app
    embedding design); with a Frame parent, embed as a child Frame
    inside the host's own layout; standalone, create our own Tk root."""
    if parent is not None:
        frame_cls = getattr(tk, "Frame", None)
        if frame_cls is not None:
            try:
                if isinstance(parent, frame_cls):
                    return frame_cls(parent, width=540, height=248)
            except Exception:
                pass
        return tk.Toplevel(parent)
    return tk.Tk()


def _make_floating_widget(tk, root, parent):
    """Persistent floating status widget for standalone mode only.

    Embedded mode (parent is a host Toplevel or Frame) deliberately
    gets None: the host owns the mainloop and placement, and a
    separate borderless always-on-top toplevel would escape the
    host's layout. Standalone (own Tk root) creates it as a child
    Toplevel of that root. Best-effort: any failure -> None."""
    if parent is not None:
        return None
    try:
        from .widget import FloatingStatusWidget
        return FloatingStatusWidget(root, tk=tk)
    except Exception:
        return None


def _rounded_rect(canvas, x1, y1, x2, y2, r, **kw):
    """Canvas rounded-rectangle via a smoothed polygon (Tk has no
    native rounded rect widget)."""
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
           x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
           x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


class ControlWindow:
    """Floating dark control panel (Skydive-style): rounded panel,
    instruction entry, accent Run / outlined Stop, cursor-speed row,
    live status. Standalone by default (own Tk root); pass `parent`
    (a host-app widget) to embed as a Toplevel — the host then owns
    the mainloop and lifecycle, we only own the widgets/status
    polling. Widget attribute names (_entry, _run_button,
    _stop_button, _speed_var, _status) are the live-test seam.
    Standalone mode also drives a persistent FloatingStatusWidget
    (_widget; None in embedded mode) from _poll_status."""

    _BG = "#0B1220"
    _PANEL = "#111827"
    _FIELD = "#1B2436"
    _EDGE = "#2B3A55"
    _TEXT = "#F3F4F6"
    _MUTED = "#8B98B8"
    _ACCENT = "#2563EB"
    _DANGER = "#F87171"

    def __init__(self, controller: GuiController, parent=None,
                 listen_mode: str | None = None):
        try:
            import tkinter as tk
        except Exception as exc:
            raise BackendUnavailable(f"tkinter unavailable: {exc}") from exc
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable("GUI requires DISPLAY (X11/XWayland).")
        self._tk = tk
        self.controller = controller
        self._widget = None
        self._status_text = "● Ready"
        self.root = _make_root(tk, parent)
        # Log Tk callback exceptions (previously only printed to stderr) while
        # preserving the original traceback behavior.
        try:
            previous_report = getattr(
                self.root, "report_callback_exception", None)

            def _report(exc_type, exc_value, exc_tb):
                if _logging_active():
                    try:
                        if isinstance(exc_value, BaseException):
                            exc_obj = exc_value
                        else:
                            exc_obj = RuntimeError(
                                f"{exc_type}: {exc_value}")
                        _logging_utils.log_exception(
                            "gui", exc_obj,
                            event="tk_callback_exception")
                    except Exception:
                        pass
                try:
                    if callable(previous_report):
                        return previous_report(exc_type, exc_value, exc_tb)
                except Exception:
                    pass
                try:
                    traceback.print_exception(exc_type, exc_value, exc_tb)
                except Exception:
                    pass

            self.root.report_callback_exception = _report
        except Exception:
            pass
        if parent is None:
            # Standalone control panel must not disappear behind other
            # windows (user-reported: panel buried under terminal).
            try:
                self.root.attributes("-topmost", True)
            except Exception:
                pass
        if hasattr(self.root, "title"):
            self.root.title("OpenSkydive")
        # App icon (generated asset in repo-root assets/): best-effort.
        try:
            from pathlib import Path as _Path
            icon_path = _Path(__file__).resolve().parent.parent / \
                "assets" / "openskydive-icon.png"
            if icon_path.exists():
                self._icon_img = tk.PhotoImage(file=str(icon_path))
                self._icon_img = self._icon_img.subsample(8, 8)
                self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass
        self.root.configure(bg=self._BG)
        if hasattr(self.root, "geometry"):
            self.root.geometry("540x248")
        # Persistent floating status pill (standalone mode only;
        # embedded mode gets None — see _make_floating_widget).
        self._widget = _make_floating_widget(tk, self.root, parent)
        font = ("DejaVu Sans", 11)
        # Rounded panel backing (canvas lowered behind all widgets).
        panel = tk.Canvas(self.root, width=540, height=248,
                          bg=self._BG, highlightthickness=0)
        panel.place(x=0, y=0, width=540, height=248)
        _rounded_rect(panel, 6, 6, 534, 242, 18,
                      fill=self._PANEL, outline=self._EDGE, width=2)
        # Header: title left, live status right.
        tk.Label(self.root, text="✿  OpenSkydive", bg=self._PANEL,
                 fg=self._TEXT, font=("DejaVu Sans", 14, "bold"),
                 anchor="w").place(x=22, y=12, width=260, height=24)
        self._status = tk.Label(self.root, text="● Ready", bg=self._PANEL,
                                fg="#34D399", font=("DejaVu Sans", 10),
                                anchor="e")
        self._status.place(x=280, y=16, width=238, height=20)
        # Instruction entry.
        self._entry = tk.Entry(
            self.root, bg=self._FIELD, fg=self._TEXT,
            insertbackground=self._TEXT, relief="flat", bd=0,
            highlightthickness=1, highlightbackground=self._EDGE,
            highlightcolor=self._ACCENT, font=("DejaVu Sans", 12))
        self._entry.place(x=22, y=46, width=496, height=36)
        self._entry.bind("<Return>", lambda _e: self._on_run())
        tk.Label(self.root,
                 text="Tell it what to do — type or speak · Esc Esc stops anytime",
                 bg=self._PANEL, fg=self._MUTED,
                 font=("DejaVu Sans", 9), anchor="w").place(x=22, y=88, width=496, height=16)
        # Actions.
        self._run_button = tk.Button(
            self.root, text="▶  Run", command=self._on_run,
            bg=self._ACCENT, fg="white", activebackground="#1D4ED8",
            activeforeground="white", relief="flat", bd=0,
            font=("DejaVu Sans", 11, "bold"), cursor="hand2")
        self._run_button.place(x=22, y=110, width=118, height=36)
        self._stop_button = tk.Button(
            self.root, text="■  Stop", command=self._on_stop,
            bg=self._FIELD, fg=self._DANGER, activebackground=self._FIELD,
            activeforeground="#FCA5A5", relief="flat", bd=0,
            highlightthickness=1, highlightbackground="#7F1D2B",
            font=("DejaVu Sans", 11, "bold"), cursor="hand2")
        self._stop_button.place(x=150, y=110, width=104, height=36)
        # Cursor-speed row: label + slider + value (fixed alignment).
        tk.Label(self.root, text="Cursor speed", bg=self._PANEL,
                 fg=self._MUTED, font=("DejaVu Sans", 10),
                 anchor="w").place(x=22, y=160, width=160, height=18)
        self._speed_value = tk.Label(self.root, text="1.0×", bg=self._PANEL,
                                     fg=self._TEXT,
                                     font=("DejaVu Sans", 10, "bold"),
                                     anchor="e")
        self._speed_value.place(x=448, y=160, width=70, height=18)
        self._speed_var = tk.DoubleVar(value=1.0)
        self._speed_scale = tk.Scale(
            self.root, from_=0.1, to=10.0, resolution=0.1,
            orient="horizontal", variable=self._speed_var, showvalue=False,
            bg=self._PANEL, fg=self._TEXT, troughcolor=self._FIELD,
            highlightthickness=0, relief="flat", bd=0,
            command=lambda _v: self._on_speed())
        self._speed_scale.place(x=22, y=180, width=496, height=26)
        # Footer: current provider/backend + model lifecycle at a glance
        # (status from server_lifecycle: loaded / unloaded — idle 60s /
        # unloaded — low memory / not loaded — low GPU memory ...).
        session = getattr(controller, "session", None)
        provider_obj = getattr(session, "provider", None)
        provider = getattr(provider_obj, "name", "?")
        if provider_is_mock(provider_obj):
            provider = "mock (offline demo)"
        backend = getattr(getattr(session, "input_backend", None), "name", "?")
        self._footer_base = f"{provider} · {backend}"
        if (getattr(provider_obj, "realtime", None) is None
                and "planned" in str(provider)):
            self._footer_base += " · LLM only"
        self._footer = tk.Label(self.root, text=self._footer_base,
                                bg=self._PANEL, fg=self._MUTED,
                                font=("DejaVu Sans", 8), anchor="w")
        self._footer.place(x=22, y=214, width=496, height=14)
        self._update_footer()
        _log_ui("window_init", {
            "embedded": parent is not None,
            "listen_mode": listen_mode,
            "footer": _safe_log_text(self._footer_base),
            **_provider_log_meta(provider_obj),
            "backend": str(backend),
        }, level=logging.DEBUG)
        self._was_running = False
        self._was_listening = False
        self._poll_scheduled = False
        self._listen_watcher = None
        self._voice_listener = None
        if parent is None and listen_mode:
            self._start_voice(listen_mode)
        # Status polling runs for the lifetime of the window so a
        # Ctrl+Space toggle after a finished run updates the panel
        # (was: polling stopped at Done, listening state went stale).
        self._schedule_poll()

    # -- voice input (Ctrl+Space listening -> STT -> instruction) -------
    def _start_voice(self, listen_mode: str) -> None:
        """Start the global Ctrl+Space listen watcher + mic/STT
        listener for standalone GUI sessions (best-effort: absent
        X11 grab or recorder just leaves text entry working)."""
        session = getattr(self.controller, "session", None)
        if session is None or getattr(session, "start_listening", None) is None:
            return
        try:
            from .gui_voice import start_listen_shortcut
            watcher, status, reason = start_listen_shortcut(
                session, mode=listen_mode)
            self._listen_watcher = watcher
            self._shortcut_status = status
            self._shortcut_reason = reason
            _log_ui("voice_shortcut", {
                "listen_mode": listen_mode,
                "status": status,
                "reason": _safe_log_text(reason) if reason else None,
            }, level=logging.DEBUG)
            if reason:
                print(f"[gui-voice] shortcut {status}: {reason}", flush=True)
        except Exception as exc:
            self._listen_watcher = None
            self._shortcut_status = "unavailable"
            self._shortcut_reason = str(exc)
            _log_ui_exception("voice_shortcut_error", exc,
                              listen_mode=listen_mode)
        try:
            from .gui_voice import GuiVoiceListener
            self._voice_listener = GuiVoiceListener(
                session, self._on_voice_transcript,
                busy=lambda: bool(getattr(self.controller, "running", False)),
                flush_on_release=(str(listen_mode or "").lower() == "ptt"),
                log=lambda m: print(f"[gui-voice] {m}", flush=True))
            self._voice_listener.start()
            _log_ui("voice_listener_start", {
                "listen_mode": listen_mode,
                "status": "started",
            })
        except Exception as exc:
            self._voice_listener = None
            _log_ui_exception("voice_listener_error", exc,
                              listen_mode=listen_mode)
            try:
                print(f"[gui-voice] listener unavailable: {exc}", flush=True)
            except Exception:
                pass

    def _on_voice_transcript(self, text: str) -> None:
        """Called from the listener thread; marshal onto the Tk thread."""
        after = getattr(getattr(self, "root", None), "after", None)
        if callable(after):
            after(0, lambda: self._submit_voice_text(text))
        else:
            self._submit_voice_text(text)

    def _submit_voice_text(self, text: str) -> bool:
        """Tk-thread slot: put a spoken transcript in the entry and
        run it through the normal instruction flow (ignored while a
        run is already active). Voice submissions preserve
        input_mode="voice"."""
        if getattr(self.controller, "running", False):
            _log_ui("voice_transcript", {
                "submitted": False,
                "reason": "busy",
                "input_mode": "voice",
                **_text_fields(text, key="transcript"),
            }, level=logging.DEBUG)
            return False
        text = (text or "").strip()
        if not text:
            _log_ui("voice_transcript", {
                "submitted": False,
                "reason": "empty",
                "input_mode": "voice",
                "transcript_chars": 0,
            }, level=logging.DEBUG)
            return False
        try:
            self._entry.delete(0, "end")
            self._entry.insert(0, text)
        except Exception:
            pass
        self._pending_input_mode = "voice"
        try:
            self._on_run()
        finally:
            self._pending_input_mode = "text"
        _log_ui("voice_transcript", {
            "submitted": True,
            "reason": None,
            "input_mode": "voice",
            **_text_fields(text, key="transcript"),
        })
        return True

    def _update_footer(self) -> None:
        footer = getattr(self, "_footer", None)
        if footer is None:
            return
        base = getattr(self, "_footer_base", None) or ""
        text = base
        fg = self._MUTED
        try:
            from . import server_lifecycle as _sl
            model_text, kind = _sl.model_status()
        except Exception:
            model_text, kind = None, ""
        if model_text:
            text = f"{base} · {model_text}" if base else model_text
            fg = {
                "loaded": "#34D399",
                "loading": "#FBBF24",
                "idle-unloaded": self._MUTED,
                "memory-unloaded": "#FBBF24",
                "blocked": "#F87171",
            }.get(kind, self._MUTED)
        try:
            footer.config(text=text, fg=fg)
        except Exception:
            pass

    # -- handlers (main thread only) ------------------------------------
    def _set_status(self, text: str, fg: str) -> None:
        self._status_text = text
        self._status.config(text=text, fg=fg)

    def _sync_widget(self, busy=None) -> None:
        """Mirror panel status into the floating widget (no-op when
        there is none: embedded mode / widget creation failed).
        busy defaults to controller.running; the listening level is
        only forwarded while running or while the displayed status
        is Listening…, so a finished run's summary (which takes
        precedence over the listening indicator) clears the pulse."""
        widget = getattr(self, "_widget", None)
        if widget is None:
            return
        controller = getattr(self, "controller", None)
        session = getattr(controller, "session", None)
        raw_level = getattr(session, "listening_level", None)
        persistent = bool(getattr(session, "listening_active", False))
        if persistent and raw_level is None:
            raw_level = 0.0  # active flag is the source of truth
        if busy is None:
            busy = bool(getattr(controller, "running", False)) \
                or persistent
        text = getattr(self, "_status_text", None)
        if text is None:
            cget = getattr(getattr(self, "_status", None), "cget", None)
            if callable(cget):
                try:
                    text = cget("text")
                except Exception:
                    text = None
            if not text:
                text = ("● Listening…" if raw_level is not None
                        else "● Running…" if busy else "● Ready")
        level = raw_level if (busy or str(text).startswith("● Listening")) \
            else None
        try:
            widget.set_status(text, busy=bool(busy), level=level)
            widget.tick()
        except Exception:
            pass

    def _on_run(self) -> None:
        mode = getattr(self, "_pending_input_mode", "text") or "text"
        self._pending_input_mode = "text"
        try:
            submitted = self.controller.submit(self._entry.get(),
                                               input_mode=mode)
        except TypeError:
            submitted = self.controller.submit(self._entry.get())
        if submitted:
            self._set_status("● Running…", "#FBBF24")
            self.controller.start_worker()
            self._was_running = True
            self._sync_widget()
            self._schedule_poll()
        else:
            err = getattr(self.controller, "last_error", None)
            if err:
                self._set_status(f"● {err}", self._DANGER)
                self._sync_widget(busy=False)

    def _schedule_poll(self) -> None:
        if getattr(self, "_poll_scheduled", False):
            return
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            return
        self._poll_scheduled = True
        after(100, self._poll_status)

    def _poll_status(self) -> None:
        self._poll_scheduled = False
        session = getattr(self.controller, "session", None)
        persistent = bool(getattr(session, "listening_active", False))
        listening = persistent or \
            getattr(session, "listening_level", None) is not None
        reschedule = False
        if self.controller.running:
            if listening:
                self._was_listening = True
                self._set_status("● Listening…", "#FBBF24")
            elif getattr(self, "_was_listening", False):
                self._was_listening = False
                self._set_status("● Running…", "#FBBF24")
            reschedule = True
        elif self._was_running and persistent:
            # Persistent listening outlives the run: keep the
            # Listening… indicator (and polling) until the user
            # explicitly stops listening — the Done summary that
            # normally takes precedence here must not swallow it.
            self._was_running = False
            self._was_listening = True
            self._set_status("● Listening…", "#FBBF24")
            reschedule = True
        elif self._was_running:
            # A finished run's summary takes precedence over the
            # (non-persistent) listening indicator (and over the
            # idle Ready state).
            self._was_running = False
            self._was_listening = False
            is_mock = provider_is_mock(getattr(session, "provider", None))
            self._set_status(
                "● " + _result_summary(self.controller.last_result,
                                       demo_mock=is_mock),
                "#FBBF24" if is_mock else "#34D399")
        elif listening:
            self._was_listening = True
            self._set_status("● Listening…", "#FBBF24")
            reschedule = True
        elif getattr(self, "_was_listening", False):
            self._was_listening = False
            self._set_status("● Ready", "#34D399")
        self._sync_widget()
        self._update_footer()
        # Continuous polling: listening can toggle at any time (even
        # after a finished run) and must refresh the UI.
        self._schedule_poll()

    def _on_stop(self) -> None:
        self.controller.stop()
        self._set_status("● Stopped", self._DANGER)
        self._sync_widget(busy=False)

    def _on_speed(self) -> None:
        try:
            speed = self.controller.set_speed(self._speed_var.get())
            self._speed_value.config(text=f"{speed:.1f}×")
        except ValueError:
            pass  # Scale always yields a float; defensive only

    def mainloop(self) -> None:
        self.root.mainloop()

    def close(self) -> None:
        watcher_stopped = False
        listener_stopped = False
        widget_closed = False
        root_destroyed = False
        try:
            watcher = getattr(self, "_listen_watcher", None)
            if watcher is not None:
                watcher.stop_watching()
                watcher_stopped = True
        except Exception as exc:
            _log_ui_exception("close_watcher_error", exc)
        try:
            listener = getattr(self, "_voice_listener", None)
            if listener is not None:
                listener.stop()
                listener_stopped = True
        except Exception as exc:
            _log_ui_exception("close_listener_error", exc)
        widget = getattr(self, "_widget", None)
        if widget is not None:
            try:
                widget.close()
                widget_closed = True
            except Exception as exc:
                _log_ui_exception("close_widget_error", exc)
            self._widget = None
        try:
            self.root.destroy()
            root_destroyed = True
        except Exception as exc:
            _log_ui_exception("close_root_error", exc)
        _log_ui("close_cleanup", {
            "watcher_stopped": watcher_stopped,
            "listener_stopped": listener_stopped,
            "widget_closed": widget_closed,
            "root_destroyed": root_destroyed,
        }, level=logging.DEBUG)


def run_gui(session, parent=None, listen_mode=None):
    """Open the control window for `session` and return it.
    Standalone (no parent): runs its mainloop (blocking). With
    `parent`: embeds as a Toplevel and returns after building —
    the host's mainloop drives it from there. `listen_mode` (standalone
    only): "toggle"/"ptt" enables the global Ctrl+Space voice listener."""
    kwargs = {"parent": parent}
    if parent is None and listen_mode:
        kwargs["listen_mode"] = listen_mode
    _log_ui("run_start", {
        "embedded": parent is not None,
        "listen_mode": listen_mode if parent is None else None,
        "session_type": type(session).__name__ if session is not None else None,
        **_provider_log_meta(getattr(session, "provider", None)),
    })
    try:
        window = ControlWindow(GuiController(session), **kwargs)
        if parent is None:
            window.mainloop()
    except Exception as exc:
        _log_ui_exception("run_error", exc,
                          embedded=parent is not None)
        raise
    _log_ui("run_stop", {
        "embedded": parent is not None,
        "status": "ok",
    })
    return window
