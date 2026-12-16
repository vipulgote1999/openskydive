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

import os
import threading

from .frames import BackendUnavailable


def parse_speed(value) -> float:
    """Parse a cursor-speed value, clamped to the session's 0.1–10 range."""
    try:
        speed = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid cursor speed: {value!r}") from exc
    return max(0.1, min(10.0, speed))


class GuiController:
    """Headless logic behind ControlWindow: submit/stop/speed against
    any session-like object (run_instruction/stop/set_cursor_speed)."""

    def __init__(self, session):
        self.session = session
        self.running = False
        self.last_result = None
        self._pending: str | None = None

    def submit(self, text) -> bool:
        """Queue an instruction. False when empty or already running."""
        text = (text or "").strip()
        if not text or self.running:
            return False
        self._pending = text
        self.running = True
        return True

    def _execute(self, text: str) -> None:
        try:
            self.last_result = self.session.run_instruction(text)
        except Exception as exc:  # surfaced in the status line, never crashes the GUI
            self.last_result = f"error: {exc}"
        finally:
            self.running = False

    def start_worker(self) -> bool:
        """Run the pending instruction on a daemon worker thread."""
        if self._pending is None:
            return False
        text, self._pending = self._pending, None
        threading.Thread(target=self._execute, args=(text,),
                         daemon=True, name="openskydive-gui-run").start()
        return True

    def pump(self) -> bool:
        """Execute the pending instruction synchronously (test seam)."""
        if self._pending is None:
            return False
        text, self._pending = self._pending, None
        self._execute(text)
        return True

    def stop(self) -> None:
        self.session.stop()

    def set_speed(self, value) -> float:
        speed = parse_speed(value)
        self.session.set_cursor_speed(speed)
        return speed


def _result_summary(result) -> str:
    executed = getattr(result, "executed", None)
    if executed is not None:
        return f"Done ({len(executed)} executed)"
    return f"Done: {result}"[:80]


def _make_root(tk, parent=None):
    """Hosting seam: with a host `parent` widget, build a Toplevel
    inside the host's Tk root (host owns the mainloop — the in-app
    embedding design); standalone, create our own Tk root."""
    if parent is not None:
        return tk.Toplevel(parent)
    return tk.Tk()


class ControlWindow:
    """Tk window: instruction entry + Run/Stop + cursor-speed scale.

    Standalone by default (own Tk root); pass `parent` (a host-app
    widget) to embed as a Toplevel — the host then owns the mainloop
    and lifecycle, we only own the toplevel's widgets/status polling.
    """

    def __init__(self, controller: GuiController, parent=None):
        try:
            import tkinter as tk
        except Exception as exc:
            raise BackendUnavailable(f"tkinter unavailable: {exc}") from exc
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable("GUI requires DISPLAY (X11/XWayland).")
        self._tk = tk
        self.controller = controller
        self.root = _make_root(tk, parent)
        self.root.title("OpenSkydive")
        tk.Label(self.root, text="Instruction:").pack(anchor="w", padx=8, pady=(8, 0))
        self._entry = tk.Entry(self.root, width=64)
        self._entry.pack(fill="x", padx=8, pady=4)
        self._entry.bind("<Return>", lambda _e: self._on_run())
        row = tk.Frame(self.root)
        row.pack(fill="x", padx=8, pady=4)
        self._run_button = tk.Button(row, text="▶ Run", command=self._on_run)
        self._run_button.pack(side="left")
        self._stop_button = tk.Button(row, text="■ Stop", command=self._on_stop)
        self._stop_button.pack(side="left", padx=6)
        tk.Label(row, text="Cursor speed:").pack(side="left", padx=(16, 0))
        self._speed_var = tk.DoubleVar(value=1.0)
        self._speed_scale = tk.Scale(
            row, from_=0.1, to=10.0, resolution=0.1, orient="horizontal",
            variable=self._speed_var, showvalue=True, length=160,
            command=lambda _v: self._on_speed())
        self._speed_scale.pack(side="left")
        self._status = tk.Label(self.root, text="Ready", anchor="w")
        self._status.pack(fill="x", padx=8, pady=(4, 8))
        self._was_running = False

    # -- handlers (main thread only) ------------------------------------
    def _on_run(self) -> None:
        if self.controller.submit(self._entry.get()):
            self._status.config(text="Running…")
            self.controller.start_worker()
            self._was_running = True
            self.root.after(100, self._poll_status)

    def _poll_status(self) -> None:
        if self.controller.running:
            self.root.after(100, self._poll_status)
            return
        if self._was_running:
            self._was_running = False
            self._status.config(
                text=_result_summary(self.controller.last_result))

    def _on_stop(self) -> None:
        self.controller.stop()
        self._status.config(text="Stopped")

    def _on_speed(self) -> None:
        try:
            self.controller.set_speed(self._speed_var.get())
        except ValueError:
            pass  # Scale always yields a float; defensive only

    def mainloop(self) -> None:
        self.root.mainloop()

    def close(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass


def run_gui(session, parent=None) -> None:
    """Open the control window for `session` and run its mainloop.
    With `parent`, embeds as a Toplevel and returns after building
    (the host's mainloop drives it from there)."""
    window = ControlWindow(GuiController(session), parent=parent)
    if parent is None:
        window.mainloop()
