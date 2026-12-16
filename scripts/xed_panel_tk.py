#!/usr/bin/env python3
"""Tk side of the xed Gtk.Socket embedding.

Builds a real AgentSession (x11 frame source, X11 input, MockProvider,
HeadlessOverlay), embeds ControlWindow as a Frame inside a Tk root
(same pattern as scripts/host_notes_app.py), prefills the instruction
from $OPENSKYDIVE_PANEL_INSTRUCTION (default "click at 960, 540"), then
prints the top-level (wm frame) window's XID as a bare integer line on
stdout and flushes — the xed plugin reads that line and reparents this
window into its Gtk.Socket via socket.add_id(xid).

Run by the install's xed plugin (contrib/xed/openskydivepanel/) with the
uv Python 3.13 interpreter that has tkinter+Tcl/Tk 9.0, e.g.:

    TCL_LIBRARY=~/.local/share/uv/python/cpython-3.13.15-linux-x86_64-gnu/lib/tcl9.0 \
    TK_LIBRARY=~/.local/share/uv/python/cpython-3.13.15-linux-x86_64-gnu/lib/tk9.0 \
    DISPLAY=:0 /tmp/opencode/osd-dexter-client/bin/python scripts/xed_panel_tk.py

Stdout is reserved for the XID protocol line; all diagnostics go to stderr.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _log(msg: str) -> None:
    print(f"[xed_panel_tk] {msg}", file=sys.stderr, flush=True)


def main() -> int:
    import tkinter as tk

    from openskydive.frames import resolve_frame_source
    from openskydive.gui import ControlWindow, GuiController
    from openskydive.input_backends import X11InputBackend
    from openskydive.overlay import HeadlessOverlay
    from openskydive.providers import MockProvider
    from openskydive.session import AgentSession, SessionConfig

    frame_source, notice = resolve_frame_source("x11")
    _log(f"frame source: {notice} ({type(frame_source).__name__})")

    session = AgentSession(
        frame_source,
        X11InputBackend(),
        MockProvider(),
        overlay=HeadlessOverlay(),
        config=SessionConfig(fps=5),
    )

    # Tk root is the X11 window the plugin embeds; the panel is a child
    # Frame inside it (Frame-embedding pattern from host_notes_app.py),
    # so embedding the root XID shows the whole 540x248 panel.
    root = tk.Tk()
    root.title("OpenSkydive")
    root.geometry("540x248")
    root.minsize(540, 248)
    root.maxsize(540, 248)

    host = tk.Frame(root, width=540, height=248)
    host.pack(fill="both", expand=True)
    host.pack_propagate(False)

    panel = ControlWindow(GuiController(session), parent=host)
    # ControlWindow's Frame-mode root is not geometry-managed by the
    # constructor (the host owns layout in that mode); place it so the
    # frame — and the widgets placed inside it — are actually mapped.
    panel.root.place(x=0, y=0, width=540, height=248)

    instruction = os.environ.get(
        "OPENSKYDIVE_PANEL_INSTRUCTION", "click at 960, 540")
    panel._entry.delete(0, "end")
    panel._entry.insert(0, instruction)
    _log(f"prefilled instruction: {instruction!r}")

    # Map the window before handing its XID to the embedding socket.
    root.update_idletasks()
    root.update()

    # Embed the FRAME (top-level) window, not root.winfo_id(): on
    # this Tk build winfo_id() is a CHILD of the shell window, and
    # socket.add_id(child) plugs the child while the decorated
    # top-level keeps floating with duplicated rendering
    # (live-verified: winfo_id …824 vs xdotool WINDOW …825;
    # `wm frame` returns the top-level …825).
    xid = int(root.tk.call("wm", "frame", root._w), 16)
    print(xid, flush=True)
    _log(f"announced XID {xid} (wm frame) on stdout; entering mainloop")

    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
