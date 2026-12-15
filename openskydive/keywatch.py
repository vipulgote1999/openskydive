"""Keyboard watcher feeding real keypresses to the session (F7).

Reads bytes from a terminal/pipe fd in a daemon thread: ESC bytes go to
``session.handle_key('Escape')`` (Esc-Esc => stop). On a real TTY the
terminal is put into raw mode for the duration and restored on stop.
This covers the focused-terminal case; a *global* X11 keyboard grab
would need the XRecord extension (not stdlib) and is documented as
not-done in SPEC.md — the Tk overlay stop button covers the GUI case.
"""
from __future__ import annotations

import os
import select
import threading


class KeyWatcher(threading.Thread):
    def __init__(self, session, fd: int = 0, inbox=None):
        super().__init__(daemon=True, name="openskydive-keywatcher")
        self.session, self.fd = session, fd
        self.inbox = inbox  # optional queue.Queue[str] for typed-ahead lines
        self._buffer = ""
        self._halt = threading.Event()
        self._termios_saved = None
        self.keys_seen: list[str] = []

    def start_watching(self) -> bool:
        if not os.isatty(self.fd):
            # Pipe/file fd: still readable (also how tests drive it).
            self.start()
            return True
        try:
            import termios
            import tty
            self._termios_saved = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
        except Exception:
            self._termios_saved = None
        self.start()
        return True

    def stop_watching(self) -> None:
        self._halt.set()
        self.join(timeout=1.0)
        if self._termios_saved is not None:
            try:
                import termios
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._termios_saved)
            except Exception:
                pass
            self._termios_saved = None

    def run(self) -> None:
        while not self._halt.is_set():
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.1)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                data = os.read(self.fd, 1)
            except OSError:
                return
            if not data:
                return
            byte = data[0]
            if byte == 0x1B:  # ESC
                self.keys_seen.append("Escape")
                self.session.handle_key("Escape")
            elif byte in (0x03,):  # Ctrl-C in raw mode
                self.keys_seen.append("Ctrl-C")
                self.session.stop()
            elif byte in (10, 13):  # Enter: queue typed-ahead line if asked
                if self.inbox is not None:
                    line = self._buffer.strip()
                    if line:
                        self.inbox.put(line)
                self._buffer = ""
            elif byte == 127:  # Backspace
                self._buffer = self._buffer[:-1]
            elif 32 <= byte < 127 and len(self._buffer) < 500:
                self._buffer += chr(byte)
            # Watcher is only active during run_instruction (raw TTY) or
            # in pipe/test mode; between instructions the REPL owns stdin.
