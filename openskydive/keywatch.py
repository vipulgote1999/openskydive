"""Keyboard watcher feeding real keypresses to the session (F7).

Reads bytes from a terminal/pipe fd in a daemon thread: ESC bytes go to
``session.handle_key('Escape', source=..., tag=...)`` when supported
(Esc-Esc => stop). On a real TTY the terminal is put into raw mode for the
duration and restored on stop. This covers the focused-terminal case; the
unfocused global X11 Escape grab lives in ``globalkey.py``.

Stop-status is exposed via ``.error``/``.last_error``, ``.warning``,
``.eof`` and ``.running``. Agent-tagged synthetic events (``EVENT_TAG``)
are ignored so the agent's own injected input can never stop the session.
"""
from __future__ import annotations

import logging
import os
import select
import threading

from . import logging_utils as _logging_utils
from .stop import (
    ESC_WINDOW_S, EVENT_TAG, REASON, EscEscDetector, call_session_stop,
    deliver_handle_key, is_agent_tagged, is_escape_key, record_stop,
)

_LOG_TEXT_LIMIT = 300


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_text(value, limit: int = _LOG_TEXT_LIMIT) -> str:
    try:
        return _logging_utils.redact(str(value))[:limit]
    except Exception:
        return "<unprintable>"


def _tag_value(tag):
    if isinstance(tag, bool):
        return int(tag)
    try:
        return int(tag)
    except Exception:
        return _safe_text(tag, 80)


def _log_watch(event: str, data: dict | None = None, *,
               level: int = logging.DEBUG) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "stop", event, data or {}, level=level, component="keywatch")
    except Exception:
        pass


def _log_key(event: str, data: dict | None = None, *,
             level: int = logging.DEBUG) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "input", event, data or {}, level=level, component="keywatch")
    except Exception:
        pass


def _warn(message: str) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.get_logger("keywatch").warning(
            _safe_text(message))
    except Exception:
        pass


def _warning_event(event: str, message: str, **extra) -> None:
    _log_watch(
        event,
        {"source": extra.pop("source", ""), "warning": _safe_text(message),
         **extra},
        level=logging.WARNING,
    )
    _warn(message)


class KeyWatcher(threading.Thread):
    def __init__(self, session, fd: int = 0, inbox=None, *,
                 source: str = "keywatch", window: float = ESC_WINDOW_S,
                 clock=None):
        super().__init__(daemon=True, name="openskydive-keywatcher")
        self.session, self.fd = session, fd
        self.inbox = inbox  # optional queue.Queue[str] for typed-ahead lines
        self.source = str(source or "keywatch")
        self._buffer = ""
        self._halt = threading.Event()
        self._termios_saved = None
        self.keys_seen: list[str] = []
        self.error: str | None = None
        self.warning: str | None = None
        self.eof = False
        self.reason: str | None = None
        self.stop_source: str | None = None
        self._esc = EscEscDetector(window=window, clock=clock)

    @property
    def last_error(self) -> str | None:
        return self.error

    @property
    def running(self) -> bool:
        return self.is_alive()

    def start_watching(self) -> bool:
        self.error = None
        is_tty = os.isatty(self.fd)
        if not is_tty:
            # Pipe/file fd: still readable (also how tests drive it).
            try:
                self.start()
            except Exception as exc:
                self.error = f"could not start keyboard watcher: {exc}"
                _warning_event(
                    "watcher_start_failed", self.error,
                    source=self.source, is_tty=False)
                return False
            _log_watch(
                "watcher_started",
                {"source": self.source, "is_tty": False, "raw_mode": False},
                level=logging.INFO,
            )
            return True
        raw_ok = False
        try:
            import termios
            import tty
            self._termios_saved = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
            raw_ok = True
        except Exception as exc:
            self._termios_saved = None
            self.warning = f"raw terminal mode unavailable: {exc}"
            _warning_event(
                "watcher_warning", self.warning, source=self.source,
                is_tty=True)
        try:
            self.start()
        except Exception as exc:
            self.error = f"could not start keyboard watcher: {exc}"
            _warning_event(
                "watcher_start_failed", self.error,
                source=self.source, is_tty=True)
            self.stop_watching()
            return False
        _log_watch(
            "watcher_started",
            {"source": self.source, "is_tty": True, "raw_mode": raw_ok},
            level=logging.INFO,
        )
        return True

    def stop_watching(self) -> None:
        self._halt.set()
        try:
            self.join(timeout=1.0)
        except RuntimeError:
            pass  # never started
        if self._termios_saved is not None:
            try:
                import termios
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._termios_saved)
            except Exception as exc:
                self.warning = f"could not restore terminal mode: {exc}"
                _warning_event(
                    "watcher_warning", self.warning, source=self.source)
            self._termios_saved = None
        _log_watch(
            "watcher_stopped",
            {
                "source": self.source,
                "reason": self.reason,
                "eof": self.eof,
                "error": _safe_text(self.error or "") or None,
            },
            level=logging.INFO,
        )

    def handle_key(self, key: str, source: str | None = None,
                   tag=0) -> bool:
        """Feed one key into the session and stop detector.

        Accepts the legacy single-argument call. Agent-tagged synthetic
        events are ignored completely. Returns True when this key completed
        the stop (or the session reported a stop).
        """
        src = self.source if source is None else str(source)
        if is_agent_tagged(tag):
            _log_watch(
                "agent_tag_ignored",
                {"handler": "keywatch", "source": src,
                 "tag": _tag_value(tag), "key": str(key)[:80]},
                level=logging.DEBUG,
            )
            return False
        hit_session = False
        try:
            hit_session = deliver_handle_key(
                self.session, key, source=src, tag=tag)
        except Exception as exc:
            self.error = f"key handler failed for {key!r}: {exc}"
            _warning_event(
                "watcher_error", self.error, source=src,
                operation="handle_key")
        hit_local = self._esc.feed(key, source=src, tag=tag)
        if hit_local or hit_session:
            if hit_local and not hit_session:
                call_session_stop(self.session)
            reason = REASON if is_escape_key(key) else "stop key"
            self.reason = reason
            self.stop_source = src
            record_stop(self.session, reason=reason, source=src)
            if not hit_local:
                _log_watch(
                    "key_stop",
                    {
                        "reason": reason,
                        "source": src,
                        "tag": _tag_value(tag),
                        "key": str(key)[:80],
                    },
                    level=logging.INFO,
                )
            return True
        return False

    def run(self) -> None:
        while not self._halt.is_set():
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.1)
            except (OSError, ValueError) as exc:
                if not self._halt.is_set():
                    self.error = f"keyboard watcher select failed: {exc}"
                    _warning_event(
                        "watcher_error", self.error, source=self.source,
                        operation="select")
                return
            if not ready:
                continue
            try:
                data = os.read(self.fd, 1)
            except OSError as exc:
                if not self._halt.is_set():
                    self.error = f"keyboard watcher read failed: {exc}"
                    _warning_event(
                        "watcher_error", self.error, source=self.source,
                        operation="read")
                return
            if not data:
                self.eof = True
                _log_watch(
                    "watcher_eof",
                    {"source": self.source, "keys_seen": len(self.keys_seen)},
                    level=logging.DEBUG,
                )
                return
            byte = data[0]
            if byte == 0x1B:  # ESC
                self.keys_seen.append("Escape")
                _log_key(
                    "key_event",
                    {"source": self.source, "key": "Escape", "byte": byte},
                    level=logging.DEBUG,
                )
                self.handle_key("Escape", source=self.source, tag=0)
            elif byte in (0x03,):  # Ctrl-C in raw mode
                self.keys_seen.append("Ctrl-C")
                self.reason = "Ctrl-C"
                self.stop_source = self.source
                _log_key(
                    "key_event",
                    {"source": self.source, "key": "Ctrl-C", "byte": byte},
                    level=logging.DEBUG,
                )
                _log_watch(
                    "key_stop",
                    {"reason": "Ctrl-C", "source": self.source,
                     "tag": 0, "key": "Ctrl-C"},
                    level=logging.INFO,
                )
                record_stop(self.session, reason="Ctrl-C", source=self.source)
                if not call_session_stop(self.session):
                    try:
                        self.session.stop()
                    except Exception as exc:
                        self.error = f"stop handler failed: {exc}"
                        _warning_event(
                            "watcher_error", self.error,
                            source=self.source, operation="stop")
            elif byte in (10, 13):  # Enter: queue typed-ahead line if asked
                _log_key(
                    "key_event",
                    {"source": self.source, "key": "Enter", "byte": byte},
                    level=logging.DEBUG,
                )
                if self.inbox is not None:
                    line = self._buffer.strip()
                    if line:
                        self.inbox.put(line)
                        _log_key(
                            "line_queued",
                            {"source": self.source, "chars": len(line)},
                            level=logging.DEBUG,
                        )
                self._buffer = ""
            elif byte == 127:  # Backspace
                self._buffer = self._buffer[:-1]
            elif 32 <= byte < 127 and len(self._buffer) < 500:
                self._buffer += chr(byte)
            # Watcher is only active during run_instruction (raw TTY) or
            # in pipe/test mode; between instructions the REPL owns stdin.
