#!/usr/bin/env python3
"""Minimal host-app embedding demo for the OpenSkydive control panel.

A tiny host Tk application that embeds ControlWindow as a Toplevel
(the in-app hosting seam): the host owns the mainloop and lifecycle;
the panel is opened/closed from the host UI. The session uses the
synthetic desktop + mock provider, so nothing acts on your real
desktop — type an instruction in the panel and press Run to watch
the loop execute on the synthetic screen.

    python3 scripts/host_app_demo.py        # needs tkinter + DISPLAY
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openskydive.frames import SyntheticFrameSource
from openskydive.gui import run_gui
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.session import AgentSession, SessionConfig


def main() -> int:
    import tkinter as tk

    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))

    host = tk.Tk()
    host.title("Host App — OpenSkydive embedding demo")
    host.geometry("420x150")
    tk.Label(host, text="Host application",
             font=("DejaVu Sans", 14, "bold")).pack(pady=(16, 4))
    tk.Label(host,
             text="OpenSkydive runs embedded as a Toplevel panel.\n"
                  "The session below uses a synthetic desktop + mock "
                  "planner — nothing touches your real screen.",
             font=("DejaVu Sans", 10)).pack(pady=4)
    state = {"window": None}

    def toggle_panel():
        if state["window"] is not None:
            state["window"].close()
            state["window"] = None
            btn.config(text="Open OpenSkydive panel")
        else:
            state["window"] = run_gui(session, parent=host)
            btn.config(text="Close OpenSkydive panel")

    btn = tk.Button(host, text="Close OpenSkydive panel",
                    command=toggle_panel, font=("DejaVu Sans", 11, "bold"))
    btn.pack(pady=12)
    host.after(400, toggle_panel)  # panel opens on startup for the demo
    host.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
