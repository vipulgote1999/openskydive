"""Voice in/out, pluggable (Skydive parity F2).

Realtime audio-token streaming into a frontier model (OpenAI's design)
is provider-dependent and out of scope; OpenSkydive instead accepts any
external speech-to-text command (whisper.cpp, vosk, a hosted STT CLI…)
via ``OPENSKYDIVE_STT_CMD`` and any text-to-speech binary
(``espeak``/``spd-say``/``flite``). Missing tools degrade to silent
text events — voice problems never crash a session. Audio itself is
never recorded or retained by OpenSkydive (F12).
"""
from __future__ import annotations

import logging
import math
import os
import queue
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
from typing import Any

from . import logging_utils as _logging_utils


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


def _safe_log_text(value: Any) -> str:
    try:
        return _logging_utils.redact(str(value))
    except Exception:
        return "<unprintable>"


def _text_fields(text: str, key: str = "text") -> dict[str, Any]:
    try:
        length = len(text or "")
    except Exception:
        length = 0
    fields: dict[str, Any] = {f"{key}_chars": length}
    if _bodies_enabled():
        fields[key] = text
    return fields


def _argv0(argv: Any) -> str:
    try:
        if argv:
            return os.path.basename(str(argv[0]))
    except Exception:
        pass
    return ""


def _log_voice(event: str, data: dict[str, Any] | None = None, *,
               level: int = logging.DEBUG,
               component: str = "voice") -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "voice", event, data or {}, level=level, component=component)
    except Exception:
        pass


def _log_voice_exception(event: str, exc: BaseException,
                         **fields: Any) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_exception(
            "voice", exc, event=event, **fields)
    except Exception:
        pass


class NullSpeechOutput:
    name = "null"

    def __init__(self):
        self.spoken: list[str] = []  # text only, never audio

    def speak(self, text: str) -> bool:
        self.spoken.append(text)
        _log_voice("tts_speak", {
            "backend": "null",
            "available": False,
            "status": "unavailable",
            "command": "",
            **_text_fields(text),
        })
        return False  # nothing audible, but the text event is kept by the session


class CommandSpeechOutput:
    name = "command-tts"

    def __init__(self, argv: list[str]):
        self.argv = argv

    @classmethod
    def discover(cls) -> "CommandSpeechOutput | None":
        for tool, tmpl in (("espeak", ["espeak", "{text}"]),
                           ("spd-say", ["spd-say", "{text}"]),
                           ("flite", ["flite", "-t", "{text}", "-o", "/dev/null"])):
            if shutil.which(tool):
                return cls(tmpl)
        return None

    def speak(self, text: str) -> bool:
        argv = [a.replace("{text}", text) for a in self.argv]
        started = time.perf_counter()
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=15)
            _log_voice("tts_speak", {
                "backend": self.name,
                "available": True,
                "status": "ok",
                "command": _argv0(self.argv),
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                **_text_fields(text),
            }, level=logging.INFO)
            return True
        except Exception as exc:
            _log_voice("tts_speak", {
                "backend": self.name,
                "available": True,
                "status": "error",
                "command": _argv0(self.argv),
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}"),
                **_text_fields(text),
            }, level=logging.WARNING)
            return False


_OUTPUT_LOG_LOCK = threading.Lock()
_LAST_OUTPUT_LOG: tuple[object, tuple] | None = None


def _log_speech_output_resolution_once(sig: tuple, data_factory, *,
                                       level: int = logging.DEBUG) -> None:
    """Log speech-output resolution only when the result changes.

    ``resolve_speech_output`` is called from the GUI state poller; logging on
    every call flooded the structured log.  Resolution itself still runs so
    tests and PATH changes observe the current tools immediately.
    """
    global _LAST_OUTPUT_LOG
    if not _logging_active():
        return
    try:
        state = _logging_utils.get_logging_state()
    except Exception:
        state = None
    with _OUTPUT_LOG_LOCK:
        previous = _LAST_OUTPUT_LOG
        if previous is not None and previous[0] is state and previous[1] == sig:
            return
        _LAST_OUTPUT_LOG = (state, sig)
    try:
        data = data_factory()
    except Exception:
        return
    _log_voice("speech_output_resolution", data, level=level)


def resolve_speech_output():
    out = CommandSpeechOutput.discover()
    if out is not None:
        notice = f"speech output via {out.argv[0]}"
        command = _argv0(out.argv)
        _log_speech_output_resolution_once(
            (True, out.name, command, notice),
            lambda: {
                "available": True,
                "backend": out.name,
                "command": command,
                "notice": _safe_log_text(notice),
            },
            level=logging.INFO,
        )
        return out, notice
    notice = "speech output unavailable (no espeak/spd-say/flite); text events only"
    _log_speech_output_resolution_once(
        (False, "null", "", notice),
        lambda: {
            "available": False,
            "backend": "null",
            "command": "",
            "notice": _safe_log_text(notice),
        },
    )
    return NullSpeechOutput(), notice


class NullSpeechInput:
    name = "null"

    def transcribe(self) -> str | None:
        return None


class CommandSpeechInput:
    """Runs an external STT command; its stdout is the transcript."""

    name = "command-stt"

    def __init__(self, argv: list[str]):
        self.argv = argv

    def transcribe(self) -> str | None:
        started = time.perf_counter()
        command = _argv0(self.argv)
        _log_voice("transcribe_start", {
            "backend": self.name,
            "command": command,
            "mode": "command",
        })
        try:
            r = subprocess.run(self.argv, capture_output=True, text=True,
                               timeout=60, check=False)
        except Exception as exc:
            _log_voice("transcribe_end", {
                "backend": self.name,
                "command": command,
                "status": "error",
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "returncode": None,
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
            }, level=logging.WARNING)
            return None
        text = (r.stdout or "").strip()
        _log_voice("transcribe_end", {
            "backend": self.name,
            "command": command,
            "status": "ok" if text else "empty",
            "duration_ms": round(
                (time.perf_counter() - started) * 1000.0, 3),
            "returncode": getattr(r, "returncode", None),
            **_text_fields(text),
        }, level=logging.INFO)
        return text or None


class MicSpeechInput:
    """Record with an external recorder, transcribe with an external STT
    command (or a callable backend such as :func:`hex_stt.transcribe`),
    then delete the audio (success, failure, or timeout; F12: never
    retained).

    recorder argv template uses ``{out}`` for the temp WAV path;
    stt argv template uses ``{audio}`` (appended if no placeholder).
    Recorder precedence for one-shot WAV capture: ``OPENSKYDIVE_RECORD_CMD``
    when set, else ``arecord`` when present.  ``OPENSKYDIVE_RECORD_STREAM_CMD``
    is intentionally streaming-only (raw chunks for realtime audio) and never
    replaces this WAV recorder.
    """

    name = "mic-stt"

    def __init__(self, recorder_argv: list[str],
                 stt_argv: list[str] | None = None, *,
                 transcriber=None):
        self.recorder_argv = recorder_argv
        self.stt_argv = stt_argv or []
        self._transcriber = transcriber
        self.last_audio_path: str | None = None

    def transcribe(self) -> str | None:
        started = time.perf_counter()
        recorder_cmd = _argv0(self.recorder_argv)
        stt_cmd = _argv0(self.stt_argv) if self._transcriber is None else "callable"
        _log_voice("transcribe_start", {
            "backend": self.name,
            "recorder": recorder_cmd,
            "stt": stt_cmd,
            "mode": "mic",
        })
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        os.unlink(path)
        self.last_audio_path = path
        temp_path = _safe_log_text(path)
        _log_voice("temp_wav_created", {
            "path": temp_path,
            "suffix": ".wav",
            "exists": False,
        }, level=logging.DEBUG, component="stt")
        status = "ok"
        error_text = None
        error_type = None
        stage = "recorder"
        try:
            rec = [a.replace("{out}", path) for a in self.recorder_argv]
            r = subprocess.run(rec, capture_output=True, timeout=30)
            if r.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
                status = "recorder_failed"
                error_type = "RecorderFailed"
                error_text = (
                    f"recorder rc={getattr(r, 'returncode', None)} "
                    f"exists={os.path.exists(path)} "
                    f"size={os.path.getsize(path) if os.path.exists(path) else 0}"
                )
                return None
            tempo = time.perf_counter()
            if self._transcriber is not None:
                stage = "transcriber"
                text = self._transcriber(path)
                stt_status = "ok"
                stt_duration = (time.perf_counter() - tempo) * 1000.0
                _log_voice("stt_backend_call", {
                    "backend": "callable",
                    "command": "callable",
                    "status": stt_status,
                    "duration_ms": round(stt_duration, 3),
                })
            else:
                stage = "stt"
                stt = [a.replace("{audio}", path) for a in self.stt_argv]
                if not any("{audio}" in a for a in self.stt_argv):
                    stt = stt + [path]
                r = subprocess.run(stt, capture_output=True, text=True, timeout=60)
                text = r.stdout or ""
                _log_voice("stt_backend_call", {
                    "backend": "command-stt",
                    "command": stt_cmd,
                    "status": "ok" if getattr(r, "returncode", 0) == 0 else "error",
                    "returncode": getattr(r, "returncode", None),
                    "duration_ms": round(
                        (time.perf_counter() - tempo) * 1000.0, 3),
                })
            text = (text or "").strip()
            if not text:
                status = "empty"
            _log_voice("transcribe_end", {
                "backend": self.name,
                "recorder": recorder_cmd,
                "stt": stt_cmd,
                "status": status,
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "recorder_returncode": getattr(r, "returncode", None),
                **_text_fields(text),
            }, level=logging.INFO)
            return text or None
        except Exception as exc:
            status = "error"
            error_type = type(exc).__name__
            error_text = _safe_log_text(f"{type(exc).__name__}: {exc}")
            _log_voice("transcribe_end", {
                "backend": self.name,
                "recorder": recorder_cmd,
                "stt": stt_cmd,
                "stage": stage,
                "status": "error",
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "error_type": error_type,
                "error": error_text,
            }, level=logging.WARNING)
            return None
        finally:
            deleted = False
            try:
                os.unlink(path)  # audio is never retained
                deleted = True
            except OSError:
                pass
            _log_voice("temp_wav_deleted", {
                "path": temp_path,
                "deleted": bool(deleted),
                "suffix": ".wav",
            }, level=logging.DEBUG, component="stt")


def _resolve_recorder(rec_raw: str | None) -> tuple[list[str], str | None]:
    """Return ``(recorder_argv, warning)`` for the configured recorder.

    An explicit ``OPENSKYDIVE_RECORD_CMD`` is preferred when set. If it is
    malformed or parses to an empty argv, fall back to ``arecord`` when
    available with a warning, otherwise return a clear invalid-command
    warning instead of silently disabling recording.

    ``OPENSKYDIVE_RECORD_STREAM_CMD`` is a separate streaming raw-audio
    source (``resolve_audio_chunk_source``) and is not used for one-shot
    WAV capture; ``OPENSKYDIVE_RECORD_CMD`` > ``arecord`` always wins here.
    """
    if rec_raw:
        rec_cmd = rec_raw.strip()
        argv: list[str] = []
        if rec_cmd:
            try:
                argv = shlex.split(rec_cmd)
            except ValueError:
                argv = []
        if argv and argv[0].strip():
            return argv, None
        if shutil.which("arecord"):
            return (["arecord", "-f", "cd", "-t", "wav", "{out}"],
                    "invalid OPENSKYDIVE_RECORD_CMD; falling back to arecord")
        return [], (
            "invalid OPENSKYDIVE_RECORD_CMD (provide a valid command with "
            "an {out} placeholder, or install arecord)")
    if shutil.which("arecord"):
        return ["arecord", "-f", "cd", "-t", "wav", "{out}"], None
    return [], None


def _log_speech_input_resolution(obj, notice: str, *, warning: str | None,
                                 recorder: str = "", stt: str = ""):
    available = not isinstance(obj, NullSpeechInput)
    _log_voice("speech_input_resolution", {
        "available": available,
        "backend": getattr(obj, "name", type(obj).__name__),
        "recorder": recorder or _argv0(
            getattr(obj, "recorder_argv", []) or []),
        "stt": stt or _argv0(getattr(obj, "argv", []) or []),
        "warning": _safe_log_text(warning) if warning else None,
        "fallback": bool(warning),
        "notice": _safe_log_text(notice),
    }, level=logging.INFO if available else logging.DEBUG)


def resolve_speech_input():
    stream_note = ""
    if os.environ.get("OPENSKYDIVE_RECORD_STREAM_CMD", "").strip():
        stream_note = (
            " (OPENSKYDIVE_RECORD_STREAM_CMD is streaming-only; one-shot mic "
            "capture uses OPENSKYDIVE_RECORD_CMD or arecord)")
    unavailable_note = ("speech input unavailable (set OPENSKYDIVE_STT_CMD "
                      "to your STT command, e.g. whisper-cli); text input still works"
                      + stream_note)
    cmd = os.environ.get("OPENSKYDIVE_STT_CMD", "").strip()
    rec_raw = os.environ.get("OPENSKYDIVE_RECORD_CMD")
    if rec_raw == "":
        rec_raw = None
    if cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if argv:
            if "{audio}" in cmd or rec_raw:
                rec_argv, rec_warning = _resolve_recorder(rec_raw)
                if rec_argv:
                    notice = (
                        f"mic speech input (recorder {rec_argv[0]}, "
                        f"STT {argv[0]}); audio deleted after transcription")
                    if rec_warning:
                        notice += f"; warning: {rec_warning}"
                    obj = MicSpeechInput(rec_argv, argv)
                    _log_speech_input_resolution(
                        obj, notice + stream_note, warning=rec_warning,
                        recorder=_argv0(rec_argv), stt=_argv0(argv))
                    return obj, notice + stream_note
                if rec_warning:
                    notice = (
                        f"speech input unavailable: {rec_warning}" + stream_note)
                    obj = NullSpeechInput()
                    _log_speech_input_resolution(obj, notice,
                                                 warning=rec_warning)
                    return obj, notice
                notice = (
                    "speech input needs a recorder: install arecord or set "
                    "OPENSKYDIVE_RECORD_CMD (with {out} placeholder)"
                    + stream_note)
                obj = NullSpeechInput()
                _log_speech_input_resolution(obj, notice, warning=None)
                return obj, notice
            notice = (
                f"speech input via OPENSKYDIVE_STT_CMD ({argv[0]})" + stream_note)
            obj = CommandSpeechInput(argv)
            _log_speech_input_resolution(obj, notice, warning=None,
                                         stt=_argv0(argv))
            return obj, notice
        _log_speech_input_resolution(NullSpeechInput(), unavailable_note,
                                     warning=None)
        return NullSpeechInput(), unavailable_note
    # No explicit STT command: auto-select the local Hex backend when
    # available (parakeet selected in Hex) and a recorder exists.
    from . import hex_stt
    rec_argv, rec_warning = _resolve_recorder(rec_raw)
    if hex_stt.is_available() and rec_argv:
        notice = (
            f"mic speech input (recorder {rec_argv[0]}, "
            f"STT {hex_stt.backend_label()}); audio deleted after transcription")
        if rec_warning:
            notice += f"; warning: {rec_warning}"
        obj = MicSpeechInput(rec_argv, transcriber=hex_stt.transcribe)
        _log_speech_input_resolution(
            obj, notice + stream_note, warning=rec_warning,
            recorder=_argv0(rec_argv), stt="hex")
        return obj, notice + stream_note
    if rec_warning:
        notice = f"speech input unavailable: {rec_warning}" + stream_note
        obj = NullSpeechInput()
        _log_speech_input_resolution(obj, notice, warning=rec_warning)
        return obj, notice
    _log_speech_input_resolution(NullSpeechInput(), unavailable_note,
                                 warning=None)
    return NullSpeechInput(), unavailable_note


_ACTIONABLE_RE = re.compile(
    r"\b(open|click|type|write|send|delete|circle|highlight|show|close|launch|press|scroll)\b",
    re.I)

_STOP_PHRASES = frozenset({
    ("stop",),
    ("stop", "it"),
    ("stop", "now"),
    ("stop", "that"),
    ("never", "mind"),
    ("nevermind",),
    ("cancel",),
    ("cancel", "it"),
    ("halt",),
    ("stopp",),
    ("arrête",),
    ("arrete",),
    ("arrête", "toi"),
    ("detente",),
    ("detén",),
    ("para",),
    ("pare",),
    ("alto",),
    ("basta",),
    ("fermati",),
    ("ruko",),
    ("bas",),
})
_STOP_TOKEN_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)


def is_stop_utterance(text: str) -> bool:
    """True when the whole transcript is one or more stop phrases.

    Punctuation and repetitions are allowed ("Stop! Stop it! Never mind."),
    but every token must be covered by a stop phrase (plus an optional
    "please"). Mixed tasks ("stop stop the music") and negations
    ("don't stop") return False.
    """
    if not isinstance(text, str):
        return False
    normalized = unicodedata.normalize("NFC", text).strip().lower()
    if not normalized:
        return False
    normalized = normalized.replace("’", "'")
    tokens = _STOP_TOKEN_RE.findall(normalized)
    if not tokens:
        return False
    n = len(tokens)
    memo: dict[tuple[int, bool], bool] = {}

    def walk(index: int, seen_stop: bool) -> bool:
        if index == n:
            return seen_stop
        key = (index, seen_stop)
        if key in memo:
            return memo[key]
        result = False
        if tokens[index] == "please":
            result = walk(index + 1, seen_stop)
        if not result:
            for phrase in _STOP_PHRASES:
                end = index + len(phrase)
                if end <= n and tuple(tokens[index:end]) == phrase:
                    if walk(end, True):
                        result = True
                        break
        memo[key] = result
        return result

    return walk(0, False)


def is_actionable_partial(text: str) -> bool:
    """True when a partial transcript has a verb AND something after it
    (object/complement) — strong enough to start the first step
    (F3 early action). A bare verb ("open", "click") waits for more."""
    if not text:
        return False
    m = _ACTIONABLE_RE.search(text.lower())
    if not m:
        return False
    rest = text[m.end():].strip(" ,.")
    return len(rest) >= 2


class StreamingSpeechInput:
    """External STT command streaming partial transcripts on stdout,
    one per line. A reader thread queues partials as they arrive so
    the session can act on an actionable partial before the final
    transcript exists. Audio handling stays in the external command;
    OpenSkydive itself records/retains no audio here either."""

    name = "streaming-stt"

    def __init__(self, argv: list[str]):
        self.argv = argv
        self._queue: queue.Queue = queue.Queue()
        self._proc = None
        self._thread = None
        self.partials: list[str] = []
        self.error: str | None = None
        self._started_at: float | None = None

    def start(self) -> bool:
        self._started_at = time.perf_counter()
        command = _argv0(self.argv)
        _log_voice("transcribe_start", {
            "backend": self.name,
            "command": command,
            "mode": "streaming",
        })
        try:
            self._proc = subprocess.Popen(
                self.argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1)
        except Exception as exc:
            self.error = str(exc)
            _log_voice("transcribe_end", {
                "backend": self.name,
                "command": command,
                "status": "error",
                "duration_ms": round(
                    (time.perf_counter() - self._started_at) * 1000.0, 3),
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
            }, level=logging.WARNING)
            return False
        self._thread = threading.Thread(target=self._reader, daemon=True,
                                        name="openskydive-stt-stream")
        self._thread.start()
        return True

    def _reader(self) -> None:
        status = "ok"
        error_type = None
        error_text = None
        try:
            for line in self._proc.stdout:
                text = line.strip()
                if text:
                    self.partials.append(text)
                    self._queue.put(text)
        except Exception as exc:
            self.error = str(exc)
            status = "error"
            error_type = type(exc).__name__
            error_text = _safe_log_text(f"{type(exc).__name__}: {exc}")
        finally:
            self._queue.put(None)  # EOF sentinel
            last = self.partials[-1] if self.partials else ""
            started = (self._started_at if self._started_at is not None
                       else time.perf_counter())
            _log_voice("transcribe_end", {
                "backend": self.name,
                "command": _argv0(self.argv),
                "status": status if status == "error"
                          else ("ok" if last else "empty"),
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "partial_count": len(self.partials),
                "error_type": error_type,
                "error": error_text,
                **_text_fields(last, key="text"),
                "last_partial_chars": len(last),
            }, level=logging.INFO if status != "error" else logging.WARNING)

    def next_partial(self, timeout: float = 30.0) -> str | None:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    @property
    def last_partial(self) -> str | None:
        return self.partials[-1] if self.partials else None

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class StreamingAudioChunkSource:
    """Binary audio chunk source: external recorder command on stdout,
    read in a thread into a queue of byte chunks (never retained
    beyond the caller's consumption)."""

    name = "streaming-audio-chunks"

    def __init__(self, argv: list[str]):
        self.argv = argv
        self._queue: queue.Queue = queue.Queue()
        self._proc = None
        self._thread = None
        self.error: str | None = None
        self._started_at: float | None = None

    def start(self) -> bool:
        self._started_at = time.perf_counter()
        command = _argv0(self.argv)
        _log_voice("audio_source_start", {
            "backend": self.name,
            "command": command,
        })
        try:
            self._proc = subprocess.Popen(
                self.argv, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        except Exception as exc:
            self.error = str(exc)
            _log_voice("audio_source_error", {
                "backend": self.name,
                "command": command,
                "status": "error",
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
            }, level=logging.WARNING)
            return False
        self._thread = threading.Thread(
            target=self._reader, daemon=True,
            name="openskydive-audio-chunks")
        self._thread.start()
        return True

    def _reader(self) -> None:
        status = "ok"
        error_type = None
        try:
            fd = self._proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self._queue.put(chunk)
        except Exception as exc:
            self.error = str(exc)
            status = "error"
            error_type = type(exc).__name__
        finally:
            self._queue.put(None)  # EOF sentinel
            started = (self._started_at if self._started_at is not None
                       else time.perf_counter())
            _log_voice("audio_source_end", {
                "backend": self.name,
                "command": _argv0(self.argv),
                "status": status,
                "error_type": error_type,
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
            })

    def chunks(self):
        """Yield byte chunks until EOF (call start() first)."""
        while True:
            item = self._queue.get(timeout=30)
            if item is None:
                return
            yield item

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def chunk_level(chunk: bytes) -> float:
    """RMS level of s16le PCM samples, normalized to 0..1
    (``rms / 32768 * 4``, clamped). Empty chunks are 0.0; an odd
    trailing byte is ignored."""
    if not chunk:
        return 0.0
    data = bytes(chunk)[:len(chunk) // 2 * 2]
    if not data:
        return 0.0
    samples = struct.unpack(f"<{len(data) // 2}h", data)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return min(1.0, rms / 32768 * 4)


def tapped_chunks(chunks, on_level):
    """Yield chunks unchanged, reporting each chunk's level via
    ``on_level(chunk_level(chunk))`` before yielding it (realtime
    listening indicator tap; audio itself is untouched)."""
    for chunk in chunks:
        on_level(chunk_level(chunk))
        yield chunk


def audio_segments(chunks, segment_bytes: int):
    """Yield fixed-size audio segments (each a one-chunk list) from a
    chunk stream, flushing the remainder at EOF. This is the
    realtime loop's segmentation: the caller runs one fresh-frame
    audio step per segment instead of draining the whole stream
    into a single clip (the pre-existing one-step behavior)."""
    if segment_bytes <= 0:
        raise ValueError("segment_bytes must be positive")
    buf = bytearray()
    for chunk in chunks:
        buf += bytes(chunk)
        while len(buf) >= segment_bytes:
            yield [bytes(buf[:segment_bytes])]
            del buf[:segment_bytes]
    if buf:
        yield [bytes(buf)]


def audio_utterances(chunks, *, rate: int = 16000, **vad_kwargs):
    """Yield utterance-sized [pcm] lists segmented by EnergyVAD.

    Ported from Freefall's live voice loop: instead of cutting the audio at
    fixed timer boundaries (which chopped mid-sentence), speech utterances
    close after the VAD's hangover silence / steady-noise escape / max cap
    and are yielded as one chunk list for the audio provider.
    """
    from .vad import EnergyVAD
    vad = EnergyVAD(rate=int(rate), **vad_kwargs)
    for chunk in chunks:
        for ev in vad.feed(chunk, emit_speech=False):
            if ev.kind == "end" and ev.pcm:
                yield [bytes(ev.pcm)]
    for ev in vad.flush():
        if ev.kind == "end" and ev.pcm:
            yield [bytes(ev.pcm)]


def resolve_audio_chunk_source():
    cmd = os.environ.get("OPENSKYDIVE_RECORD_STREAM_CMD", "").strip()
    if cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if argv:
            notice = (
                f"streaming audio chunks via OPENSKYDIVE_RECORD_STREAM_CMD ({argv[0]})")
            _log_voice("audio_source_resolution", {
                "available": True,
                "backend": StreamingAudioChunkSource.name,
                "command": _argv0(argv),
                "notice": _safe_log_text(notice),
            }, level=logging.INFO)
            return StreamingAudioChunkSource(argv), notice
    notice = ("streaming audio chunk source unavailable "
              "(set OPENSKYDIVE_RECORD_STREAM_CMD to a recorder "
              "command writing raw audio to stdout)")
    _log_voice("audio_source_resolution", {
        "available": False,
        "backend": "none",
        "command": "",
        "notice": _safe_log_text(notice),
    })
    return None, notice


def resolve_speech_stream():
    cmd = os.environ.get("OPENSKYDIVE_STT_STREAM_CMD", "").strip()
    if cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if argv:
            notice = (
                f"streaming speech via OPENSKYDIVE_STT_STREAM_CMD ({argv[0]}); "
                "one partial transcript per stdout line")
            _log_voice("speech_stream_resolution", {
                "available": True,
                "backend": StreamingSpeechInput.name,
                "command": _argv0(argv),
                "notice": _safe_log_text(notice),
            }, level=logging.INFO)
            return StreamingSpeechInput(argv), notice
    notice = ("streaming speech unavailable (set OPENSKYDIVE_STT_STREAM_CMD "
              "to a command printing partial transcripts line-by-line)")
    _log_voice("speech_stream_resolution", {
        "available": False,
        "backend": "none",
        "command": "",
        "notice": _safe_log_text(notice),
    })
    return None, notice
