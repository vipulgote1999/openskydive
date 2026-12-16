#!/usr/bin/env python3
"""Specific host application embedding demo: a minimal notes app.

The OpenSkydive control panel is embedded as a child Frame inside
this host window's own layout (right sidebar) — not a separate
window. The host owns the mainloop, the notes editor, and Save;
the panel runs a synthetic+mock session so nothing acts on your
real desktop.

    python3 scripts/host_notes_app.py     # needs tkinter + DISPLAY
    # Save writes the note to /tmp/opencode/notes-demo.txt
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

SAVE_PATH = Path("/tmp/opencode/notes-demo.txt")


def main() -> int:
    import tkinter as tk

    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))

    host = tk.Tk()
    host.title("Notes — OpenSkydive embedding demo")
    host.geometry("940x300")

    editor = tk.Text(host, wrap="word", font=("DejaVu Sans", 12),
                     bg="#1B2436", fg="#F3F4F6",
                     insertbackground="#F3F4F6")
    editor.pack(side="left", fill="both", expand=True, padx=6, pady=6)
    editor.insert("1.0", "Meeting notes:\n- demo embedded panel\n")

    sidebar = tk.Frame(host, width=540, height=248)
    sidebar.pack(side="right", padx=6, pady=6)
    sidebar.pack_propagate(False)
    panel = run_gui(session, parent=sidebar)  # embedded child Frame

    status = tk.Label(host, text="", font=("DejaVu Sans", 9))
    status.pack(side="bottom", fill="x")

    def save():
        SAVE_PATH.parent.mkdir(parents=True, exist_ok=True)
        SAVE_PATH.write_text(editor.get("1.0", "end"))
        status.config(text=f"saved to {SAVE_PATH}")

    tk.Button(host, text="Save note", command=save,
              font=("DejaVu Sans", 11, "bold")).pack(side="bottom", pady=6)
    host.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
