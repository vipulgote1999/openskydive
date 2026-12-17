"""Early transcription during the end-of-speech pause.

Ported from Freefall's ``audio/early.py`` (MIT) to a thread-based local STT
flow.  While streaming microphone audio, people stop talking a few hundred
ms before the VAD hangover ends (500 ms).  Once the speaker has been quiet
for `pause_ms` (250 ms) what was said so far is transcribed in a background
thread; if the rest of the utterance is only quiet, that transcript is used
at hangover end (so the hangover no longer adds a whole transcription to
latency).  If speech resumes after the pause started a run, the early
transcript is discarded and the full utterance is transcribed normally.

The decision of when to start is the only new part: the same STT object
transcribes the same audio snapshot (minus trailing quiet), and the result
still passes through the same cleaning/stop-word/gate handling as any other
transcript.  For local STT (Hex/Whisper) a discarded run costs only CPU.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .utterance import SILENCE_DBFS
from .vad import rms_dbfs

MODES = ("auto", "on", "off")
WINDOW_MS = 30


def check_mode(value) -> str:
    mode = str(value or "auto").strip().lower()
    if mode not in MODES:
        raise ValueError(
            f"stt_early must be one of {', '.join(MODES)} (got {value!r})")
    return mode


def early_enabled(env=None) -> bool:
    """Environment toggle OPENSKYDIVE_STT_EARLY (auto/on default, off disables)."""
    import os
    env = os.environ if env is None else env
    raw = str(env.get("OPENSKYDIVE_STT_EARLY", "auto") or "auto").strip().lower()
    if raw in ("0", "off", "false", "no", "disable", "disabled"):
        return False
    return raw in ("", "auto", "1", "on", "true", "yes", "enable", "enabled")


@dataclass
class EarlyStats:
    started: int = 0
    used: int = 0
    discarded: int = 0
    wait_ms: float = 0.0


@dataclass
class EarlyTranscriber:
    """Watches one utterance as chunks arrive and transcribes the pause early.

    feed(chunk, audio) after the chunk is part of the utterance; `audio` is
    the whole utterance bytes or a callable returning them (copied only when
    an early run starts).  take() at the end returns the early transcript
    when it covers everything spoken, else None (caller transcribes fully).
    """

    stt: object
    rate: int = 16000
    pause_ms: int = 250
    margin_db: float = 12.0
    min_db: float = -45.0
    after_margin_db: float = 6.0
    after_min_db: float = SILENCE_DBFS + 3.0
    noise_db: float = -60.0
    stats: EarlyStats = field(default_factory=EarlyStats)
    _heard: bool = False
    _silent: int = 0
    _snap_len: int | None = None
    _valid: bool = False
    _thread: threading.Thread | None = None
    _result: str | None = None
    _error: BaseException | None = None
    _done: threading.Event | None = None
    _rest: bytes = b""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def _window_bytes(self) -> int:
        return max(2, int(self.rate * WINDOW_MS / 1000) * 2)

    def _level(self, window: bytes) -> str:
        db = rms_dbfs(window)
        if db > max(self.min_db, self.noise_db + self.margin_db):
            return "voice"
        sound = db > max(self.after_margin_db,
                         self.noise_db + self.after_margin_db)
        if not self._heard or not sound:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        return "sound" if sound else "quiet"

    def feed(self, chunk: bytes, audio=None) -> None:
        if not chunk:
            return
        with self._lock:
            data = self._rest + bytes(chunk)
            step = self._window_bytes
            whole = len(data) - len(data) % step
            self._rest = data[whole:]
            for i in range(0, whole, step):
                level = self._level(data[i:i + step])
                if level == "quiet" or (level == "sound" and not self._heard):
                    self._silent += step // 2
                    continue
                if level == "voice":
                    self._heard = True
                self._silent = 0
                if self._snap_len is not None and self._valid:
                    # They went on talking (maybe softly): snapshot incomplete.
                    self._valid = False
                    self.stats.discarded += 1
            if (self._heard
                    and self._silent * 1000 >= self.pause_ms * self.rate
                    and not self._valid
                    and (self._thread is None or not self._thread.is_alive())
                    and self._snap_len is None):
                pcm = audio() if callable(audio) else bytes(audio or b"")
                if pcm:
                    self._start(bytes(pcm))

    def _start(self, pcm: bytes) -> None:
        self._snap_len = len(pcm)
        self._valid = True
        self._result = None
        self._error = None
        done = threading.Event()
        self._done = done
        self.stats.started += 1

        def run():
            try:
                text = self.stt.transcribe(pcm)
                with self._lock:
                    self._result = str(text) if text is not None else None
            except BaseException as exc:  # captured for take()
                with self._lock:
                    self._error = exc
            finally:
                done.set()

        self._thread = threading.Thread(
            target=run, name="openskydive-early-stt", daemon=True)
        self._thread.start()

    def take(self) -> str | None:
        """Use the early transcript if it covers the whole utterance."""
        with self._lock:
            thread = self._thread
            valid = self._valid
            done = self._done
            self._thread = None
            self._done = None
            self._valid = False
            self._snap_len = None
        if thread is None:
            return None
        t0 = time.perf_counter()
        if done is not None:
            done.wait()
        thread.join(timeout=0.1)
        if not valid:
            return None
        with self._lock:
            text = self._result
            err = self._error
        if err is not None or not (text or "").strip():
            return None
        self.stats.used += 1
        self.stats.wait_ms = (time.perf_counter() - t0) * 1000.0
        return text

    def cancel(self) -> None:
        """Drop any early run (utterance discarded or listener stopping)."""
        with self._lock:
            thread = self._thread
            done = self._done
            self._thread = None
            self._done = None
            self._valid = False
            self._snap_len = None
        if done is not None:
            done.wait(timeout=2.0)
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.05)
