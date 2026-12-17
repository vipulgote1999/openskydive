"""Voice input for the GUI control window.

Ctrl+Space (the same global watcher used by the CLI) flips the
session's persistent listening state; a background listener thread
captures 16 kHz mono s16le PCM from the microphone in fixed segments
(``segment_s``, default 3 s), transcribes each segment locally and
hands the transcript to the GUI as a normal instruction. The default
``auto`` backend prefers the local Hex CLI (Parakeet Unified English,
``hex transcribe``, via ``openskydive.hex_stt``) when installed and
falls back to in-process faster-whisper (cached small.en model, CPU
int8). Select with ``OPENSKYDIVE_GUI_STT=hex|whisper|auto``. Unknown
values log a warning and use ``auto``. Audio is written to a temp WAV
only for the Hex call, deleted on completion/failure/timeout, and chunks
are analysed in memory only — audio is never retained (F12).
"""
from __future__ import annotations

import importlib.util
import logging
import os
import shlex
import shutil
import threading
import time

from . import logging_utils as _logging_utils

_RECORD_RATE = 16000
_BYTES_PER_SAMPLE = 2
_GUI_HEX_TIMEOUT = 15.0
DEFAULT_WHISPER_MODEL = "small.en"
_BACKEND_LOG_LOCK = threading.Lock()
_LAST_BACKEND_LOG: tuple | None = None
_STATUS_LOG_LOCK = threading.Lock()
_LAST_STATUS_LOG: tuple | None = None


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


def _text_fields(text, key: str = "text") -> dict:
    try:
        length = len(text or "")
    except Exception:
        length = 0
    fields = {f"{key}_chars": length}
    if _bodies_enabled():
        fields[key] = text
    return fields


def _argv0(argv) -> str:
    try:
        if argv:
            return os.path.basename(str(argv[0]))
    except Exception:
        pass
    return ""


def _log_voice(event: str, data: dict | None = None, *,
               level: int = logging.DEBUG) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "voice", event, data or {}, level=level, component="gui_voice")
    except Exception:
        pass


def _decider_label(decider) -> str:
    if decider is None:
        return "none"
    for attr in ("backend", "name"):
        try:
            value = getattr(decider, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        except Exception:
            pass
    return type(decider).__name__


class VoiceTranscriber:
    """Local speech-to-text over raw s16le 16 kHz mono PCM.

    In ``auto`` mode (default) uses the local Hex CLI when available
    and falls back to in-process faster-whisper. Faster-whisper model
    loading is lazy and cached; the encoder/decoder runs on CPU (int8)
    using the local Hugging Face cache only, so it works offline. Any
    failure degrades to an empty transcript (the listener simply keeps
    listening)."""

    def __init__(self, model: str = "small.en", model_factory=None,
                 log=None, backend: str | None = None):
        self.model_name = model
        self._model_factory = model_factory
        self._model = None
        self._backend = backend
        self._lock = threading.Lock()
        self._log = log or (lambda _m: None)
        self.last_audio_path: str | None = None
        _log_voice("transcriber_init", {
            "model": self.model_name,
            "backend": self._backend,
            "has_model_factory": self._model_factory is not None,
        })

    def _set_last_audio_path(self, path: str) -> None:
        self.last_audio_path = path

    def backend_label(self) -> str:
        """Human-readable STT backend label without loading any model."""
        backend, _fallback = self._resolve_backend()
        if backend == "hex":
            try:
                from . import hex_stt
                label = hex_stt.backend_label()
            except Exception:
                label = "Hex"
        else:
            label = f"faster-whisper {self.model_name}"
        _log_voice("backend_label", {
            "backend": backend,
            "model": self.model_name,
            "label": label,
        })
        return label

    @property
    def backend(self) -> str:
        """Effective backend name ("hex" or "whisper") without model load."""
        backend, _fallback = self._resolve_backend()
        return backend

    def _log_backend_selection(self, requested, choice: str, backend: str,
                               fallback: bool) -> None:
        global _LAST_BACKEND_LOG
        if not _logging_active():
            return
        sig = (str(requested), choice, backend, bool(fallback),
               self.model_name)
        try:
            state = _logging_utils.get_logging_state()
        except Exception:
            state = None
        with _BACKEND_LOG_LOCK:
            if (_LAST_BACKEND_LOG is not None
                    and _LAST_BACKEND_LOG[0] is state
                    and _LAST_BACKEND_LOG[1] == sig):
                return
            _LAST_BACKEND_LOG = (state, sig)
        label = (f"faster-whisper {self.model_name}" if backend == "whisper"
                 else "Hex")
        _log_voice("backend_select", {
            "requested": _safe_log_text(requested),
            "choice": choice,
            "backend": backend,
            "allow_whisper_fallback": bool(fallback),
            "model": self.model_name,
            "label": label,
            "auto": choice == "auto",
        })

    def _resolve_backend(self) -> tuple[str, bool]:
        """Return (backend, allow_whisper_fallback)."""
        raw = self._backend
        if raw is None:
            raw = os.environ.get("OPENSKYDIVE_GUI_STT", "auto")
        raw_display = raw
        choice = (raw or "auto").strip().lower()
        if choice not in ("auto", "hex", "whisper"):
            message = f"unknown OPENSKYDIVE_GUI_STT={raw_display!r}; using auto"
            self._log(message)
            _log_voice("backend_warning", {
                "reason": "unknown_backend",
                "requested": _safe_log_text(raw_display),
                "message": _safe_log_text(message),
            }, level=logging.WARNING)
            choice = "auto"
        if choice == "whisper":
            self._log_backend_selection(raw_display, choice, "whisper", False)
            return "whisper", False
        if choice == "hex":
            self._log_backend_selection(raw_display, choice, "hex", False)
            return "hex", False
        from . import hex_stt
        backend = "hex" if hex_stt.is_available() else "whisper"
        self._log_backend_selection(raw_display, choice, backend, True)
        return backend, True

    def _get_model(self):
        with self._lock:
            if self._model is None:
                if self._model_factory is not None:
                    self._model = self._model_factory()
                else:
                    from faster_whisper import WhisperModel
                    self._model = WhisperModel(
                        self.model_name, device="cpu",
                        compute_type="int8", local_files_only=True)
            return self._model

    def _decode(self, pcm: bytes):
        """s16le mono PCM -> float32 numpy samples (faster-whisper)
        or a plain float list when numpy is unavailable (test hosts)."""
        n = len(pcm) // _BYTES_PER_SAMPLE
        if n <= 0:
            return []
        try:
            import numpy as np
            return (np.frombuffer(pcm[:n * _BYTES_PER_SAMPLE],
                                  dtype="<i2").astype("float32") / 32768.0)
        except Exception:
            import array
            a = array.array("h")
            a.frombytes(pcm[:n * _BYTES_PER_SAMPLE])
            if os.sys.byteorder != "little":
                a.byteswap()
            return [x / 32768.0 for x in a]

    def transcribe(self, pcm: bytes) -> str:
        started = time.perf_counter()
        if not pcm:
            _log_voice("transcribe_skip", {"reason": "empty_audio"})
            return ""
        _log_voice("transcribe_start", {
            "pcm_bytes": len(pcm),
            "model": self.model_name,
        })
        try:
            samples = self._decode(pcm)
            if len(samples) == 0:
                _log_voice("transcribe_skip", {
                    "reason": "no_samples",
                    "pcm_bytes": len(pcm),
                })
                return ""
            # Silence gate: skip the model on near-silent chunks.
            try:
                import numpy as np
                rms = float((samples * samples).mean()) ** 0.5
            except Exception:
                rms = (sum(float(x) * float(x) for x in samples)
                       / len(samples)) ** 0.5
            if rms < 1e-4:
                _log_voice("silence_gate_skip", {
                    "rms": round(float(rms), 8),
                    "samples": len(samples),
                    "threshold": 1e-4,
                })
                return ""
            backend, fallback = self._resolve_backend()
            if backend == "hex":
                from . import hex_stt
                hex_start = time.perf_counter()
                try:
                    timeout = hex_stt.resolve_timeout(
                        default=_GUI_HEX_TIMEOUT)
                    text = hex_stt.transcribe_pcm(
                        pcm, timeout=timeout,
                        on_temp_path=self._set_last_audio_path).strip()
                    try:
                        hex_label = hex_stt.backend_label()
                    except Exception:
                        hex_label = "Hex"
                    _log_voice("transcribe_end", {
                        "backend": "hex",
                        "model": hex_label,
                        "status": "ok" if text else "empty",
                        "duration_ms": round(
                            (time.perf_counter() - started) * 1000.0, 3),
                        "backend_duration_ms": round(
                            (time.perf_counter() - hex_start) * 1000.0, 3),
                        "pcm_bytes": len(pcm),
                        **_text_fields(text, key="transcript"),
                    }, level=logging.INFO if text else logging.DEBUG)
                    return text
                except Exception as exc:
                    message = f"hex stt error: {exc}"
                    self._log(message)
                    error_text = _safe_log_text(
                        f"{type(exc).__name__}: {exc}")
                    _log_voice("backend_error", {
                        "backend": "hex",
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "error": error_text,
                        "fallback": bool(fallback),
                        "duration_ms": round(
                            (time.perf_counter() - hex_start) * 1000.0, 3),
                        "message": _safe_log_text(message),
                    }, level=logging.WARNING)
                    if not fallback:
                        _log_voice("transcribe_end", {
                            "backend": "hex",
                            "model": self.model_name,
                            "status": "error",
                            "duration_ms": round(
                                (time.perf_counter() - started) * 1000.0, 3),
                            "error_type": type(exc).__name__,
                            "error": error_text,
                            "pcm_bytes": len(pcm),
                        }, level=logging.WARNING)
                        return ""
                    _log_voice("backend_fallback", {
                        "from": "hex",
                        "to": "whisper",
                        "model": self.model_name,
                        "reason": error_text,
                        "duration_ms": round(
                            (time.perf_counter() - hex_start) * 1000.0, 3),
                    }, level=logging.INFO)
            whisper_start = time.perf_counter()
            segments, _info = self._get_model().transcribe(
                samples, language="en")
            text = " ".join(s.text.strip() for s in segments).strip()
            _log_voice("transcribe_end", {
                "backend": "whisper",
                "model": self.model_name,
                "status": "ok" if text else "empty",
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "backend_duration_ms": round(
                    (time.perf_counter() - whisper_start) * 1000.0, 3),
                "samples": len(samples),
                "pcm_bytes": len(pcm),
                **_text_fields(text, key="transcript"),
            }, level=logging.INFO if text else logging.DEBUG)
            return text
        except Exception as exc:
            message = f"stt error: {exc}"
            self._log(message)
            _log_voice("transcribe_end", {
                "backend": "unknown",
                "model": self.model_name,
                "status": "error",
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "message": _safe_log_text(message),
                "pcm_bytes": len(pcm),
            }, level=logging.WARNING)
            return ""


def _stt_mode(backend: str | None = None) -> str:
    raw = backend
    if raw is None:
        raw = os.environ.get("OPENSKYDIVE_GUI_STT", "auto")
    choice = (raw or "auto").strip().lower()
    if choice not in ("auto", "hex", "whisper"):
        choice = "auto"
    return choice


def _whisper_available() -> bool:
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def _recorder_info() -> tuple[str | None, bool]:
    """Resolve the GUI mic recorder without starting or recording anything."""
    cmd = (os.environ.get("OPENSKYDIVE_RECORD_STREAM_CMD", "") or "").strip()
    if cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if argv and argv[0].strip():
            return argv[0], True
    arecord = shutil.which("arecord")
    if arecord:
        return "arecord", True
    return None, False


def _voice_status_compute(transcriber: "VoiceTranscriber | None" = None) -> dict:
    """Safe, side-effect-free voice input status for UI/snapshot labels.

    Never records audio, starts a process, loads a model, or mutates state.
    """
    mode = _stt_mode(getattr(transcriber, "_backend", None)
                     if transcriber is not None else None)
    model_name = (getattr(transcriber, "model_name", None)
                  or DEFAULT_WHISPER_MODEL)
    recorder, recorder_ok = _recorder_info()
    hex_ok = False
    hex_label = "Hex"
    try:
        from . import hex_stt
        hex_ok = bool(hex_stt.is_available())
        if hex_ok:
            hex_label = hex_stt.backend_label()
    except Exception:
        hex_ok = False
    whisper_ok = _whisper_available()
    whisper_label = f"faster-whisper {model_name}"
    if not recorder_ok:
        return {
            "available": False,
            "backend": "unavailable",
            "mode": mode,
            "label": "Voice unavailable — no microphone recorder "
                     "(install arecord or set OPENSKYDIVE_RECORD_STREAM_CMD)",
            "recorder": None,
            "hex": bool(hex_ok),
            "whisper": bool(whisper_ok),
        }
    if mode == "hex":
        if hex_ok:
            return {
                "available": True, "backend": "hex", "mode": mode,
                "label": f"{hex_label} · mic {recorder}",
                "recorder": recorder, "hex": True, "whisper": bool(whisper_ok),
            }
        return {
            "available": False, "backend": "unavailable", "mode": mode,
            "label": "Voice unavailable — Hex CLI or local speech model missing",
            "recorder": recorder, "hex": False, "whisper": bool(whisper_ok),
        }
    if mode == "whisper":
        if whisper_ok:
            return {
                "available": True, "backend": "whisper", "mode": mode,
                "label": f"{whisper_label} · mic {recorder}",
                "recorder": recorder, "hex": bool(hex_ok), "whisper": True,
            }
        return {
            "available": False, "backend": "unavailable", "mode": mode,
            "label": "Voice unavailable — faster-whisper is not installed",
            "recorder": recorder, "hex": bool(hex_ok), "whisper": False,
        }
    # auto: prefer the local Hex backend, fall back to faster-whisper.
    if hex_ok:
        return {
            "available": True, "backend": "hex", "mode": "auto",
            "label": f"Auto → {hex_label} · mic {recorder}",
            "recorder": recorder, "hex": True, "whisper": bool(whisper_ok),
        }
    if whisper_ok:
        return {
            "available": True, "backend": "whisper", "mode": "auto",
            "label": f"Auto → {whisper_label} · mic {recorder}",
            "recorder": recorder, "hex": False, "whisper": True,
        }
    return {
        "available": False, "backend": "unavailable", "mode": "auto",
        "label": "Voice unavailable — install Hex or faster-whisper",
        "recorder": recorder, "hex": False, "whisper": False,
    }


def voice_status(transcriber: "VoiceTranscriber | None" = None) -> dict:
    """Return side-effect-free voice status and log backend selection once."""
    global _LAST_STATUS_LOG
    status = _voice_status_compute(transcriber)
    if _logging_active():
        try:
            sig = (
                status.get("available"), status.get("backend"),
                status.get("mode"), status.get("label"),
                status.get("recorder"), status.get("hex"),
                status.get("whisper"),
            )
            try:
                state = _logging_utils.get_logging_state()
            except Exception:
                state = None
            should_log = False
            with _STATUS_LOG_LOCK:
                if (_LAST_STATUS_LOG is None
                        or _LAST_STATUS_LOG[0] is not state
                        or _LAST_STATUS_LOG[1] != sig):
                    _LAST_STATUS_LOG = (state, sig)
                    should_log = True
            if should_log:
                _log_voice("voice_status", {
                    "available": bool(status.get("available")),
                    "backend": status.get("backend"),
                    "mode": status.get("mode"),
                    "label": _safe_log_text(status.get("label")),
                    "recorder": _argv0([status.get("recorder")])
                    if status.get("recorder") else None,
                    "hex": bool(status.get("hex")),
                    "whisper": bool(status.get("whisper")),
                }, level=logging.INFO if status.get("available")
                    else logging.DEBUG)
        except Exception:
            pass
    return status


def gate_voice_transcript(session, text: str, *, cache: dict | None = None,
                          log=None) -> bool:
    """Gate one GUI voice transcript through the shared decider helper.

    Returns True (allow) when no decider is configured, the transcript is
    empty, the decider accepts it, or the gate fails open. Missing/out-of-
    range/malformed replies and exceptions fail open with a redacted
    warning sent to ``log``; valid negative verdicts are dropped quietly.
    The shared helper caches valid verdicts under ``text`` when ``cache``
    is supplied (per utterance/stream).
    """
    cfg = getattr(session, "config", None)
    decider = getattr(cfg, "decider", None) if cfg is not None else None
    if decider is None or not text:
        reason = "decider_disabled" if decider is None else "empty_transcript"
        _log_voice("voice_gate", {
            "verdict": True,
            "blocked": False,
            "fail_open": False,
            "skipped": True,
            "reason": reason,
            "error": None,
            "cached": False,
            "decider": _decider_label(decider),
            "threshold": getattr(decider, "addressed_threshold", None)
            if decider is not None else None,
            "probs": {},
            "transcript_chars": len(text or ""),
            **_text_fields(text, key="transcript"),
        })
        return True
    from .decide import voice_gate_sync

    started = time.perf_counter()
    # Voice addressing is text-only; Ollaya renders this as "User says: ...".
    result = voice_gate_sync(decider, text, cache=cache)
    duration_ms = (time.perf_counter() - started) * 1000.0
    _log_voice("voice_gate", {
        "verdict": bool(result.verdict),
        "blocked": (not bool(result.verdict)) and not bool(result.error),
        "fail_open": bool(result.error),
        "skipped": False,
        "reason": result.reason,
        "error": result.error,
        "cached": bool(result.cached),
        "decider": _decider_label(decider),
        "threshold": getattr(decider, "addressed_threshold", None),
        "probs": dict(result.probs or {}),
        "duration_ms": round(duration_ms, 3),
        "cache_provided": cache is not None,
        "cache_size": len(cache) if isinstance(cache, dict) else None,
        "transcript_chars": len(text or ""),
        **_text_fields(text, key="transcript"),
    }, level=logging.WARNING if result.error else logging.INFO)
    logger = log
    if result.error:
        if callable(logger):
            try:
                logger(f"decider check failed ({result.error}); "
                       "allowing voice request")
            except Exception:
                pass
    elif not result.verdict:
        if callable(logger):
            try:
                logger(f"voice transcript ignored ({result.reason})")
            except Exception:
                pass
    return bool(result.verdict)


def start_listen_shortcut(session, mode: str = "toggle"):
    """Start the X11 global Ctrl+Space watcher and report its real state.

    Returns ``(watcher, status, reason)`` where status is ``"active"`` or
    ``"unavailable"`` and reason is a redacted availability/error string.
    Best-effort: never raises; no DISPLAY or missing libX11 degrades to
    unavailable so the UI can show a truthful shortcut hint.
    """
    from .redact import redact

    def _finish(watcher, status: str, reason: str | None):
        _log_voice("shortcut", {
            "mode": mode,
            "status": status,
            "available": status == "active",
            "reason": _safe_log_text(reason) if reason else None,
        }, level=logging.INFO if status == "active" else logging.DEBUG)
        return watcher, status, reason

    try:
        from . import globalkey as gk
    except Exception as exc:
        return _finish(
            None, "unavailable",
            redact(f"global shortcut unavailable ({type(exc).__name__})"))
    watcher = None
    try:
        if all(hasattr(gk, name) for name in (
                "ListenToggleStateMachine", "GlobalGrabWatcher",
                "LISTEN_KEYSYM", "LISTEN_MODIFIERS")):
            machine = gk.ListenToggleStateMachine(session, mode=mode)
            watcher = gk.GlobalGrabWatcher(
                session, keysym=gk.LISTEN_KEYSYM,
                modifiers=gk.LISTEN_MODIFIERS,
                on_press=machine.on_press,
                on_release=machine.on_release,
                grab_mode=getattr(gk, "GRAB_MODE_SYNC", 1),
                state_machine=machine)
            if watcher.start_watching():
                watcher.listen_machine = machine
                return _finish(watcher, "active", None)
            reason = getattr(watcher, "error", None) or "global grab failed"
            return _finish(None, "unavailable", redact(str(reason)))
        watcher = gk.start_listen_watcher(session, mode=mode)
        if watcher is not None:
            return _finish(watcher, "active", None)
        return _finish(None, "unavailable",
                       "global shortcut listener unavailable")
    except Exception as exc:
        try:
            watcher = gk.start_listen_watcher(session, mode=mode)
            if watcher is not None:
                return _finish(watcher, "active", None)
        except Exception:
            pass
        return _finish(
            None, "unavailable",
            redact(f"global shortcut failed ({type(exc).__name__}: {exc})"))


class GuiVoiceListener(threading.Thread):
    """Background capture thread: while ``session.listening_active`` is
    true, record mic PCM in fixed segments, transcribe each segment,
    and call ``on_transcript(text)`` for non-empty speech. Pauses
    while ``busy()`` is true (an instruction is executing)."""

    def __init__(self, session, on_transcript, stt=None,
                 segment_s: float = 3.0, source_factory=None,
                 busy=None, poll_s: float = 0.1, log=None,
                 flush_on_release: bool = False, early: bool | None = None):
        super().__init__(daemon=True, name="openskydive-gui-voice")
        self._session = session
        self._on_transcript = on_transcript
        self._stt = stt or VoiceTranscriber(log=log)
        self._segment_s = max(0.05, float(segment_s))
        self._source_factory = source_factory
        self._busy = busy or (lambda: False)
        self._poll_s = float(poll_s)
        self._flush_on_release = bool(flush_on_release)
        self._early = early
        self._stop_event = threading.Event()
        self._source = None
        self._log = log or (lambda _m: None)
        self.stt_state = "idle"
        self.last_error: str | None = None

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        try:
            label = ""
            getter = getattr(self._stt, "backend_label", None)
            if callable(getter):
                try:
                    label = str(getter())
                except Exception:
                    label = ""
            _log_voice("listener_start", {
                "segment_s": self._segment_s,
                "poll_s": self._poll_s,
                "has_source_factory": self._source_factory is not None,
                "backend_label": _safe_log_text(label) if label else None,
                "model": getattr(self._stt, "model_name", None),
            }, level=logging.INFO)
        except Exception:
            pass
        return super().start()

    def stop(self) -> None:
        self._stop_event.set()
        src = self._source
        if src is not None:
            try:
                src.close()
            except Exception as exc:
                _log_voice("listener_source_close_error", {
                    "error_type": type(exc).__name__,
                    "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                }, level=logging.WARNING)
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=2.0)
        _log_voice("listener_stop", {
            "alive": bool(self.is_alive()),
            "stt_state": self.stt_state,
            "last_error": _safe_log_text(self.last_error)
            if self.last_error else None,
        }, level=logging.INFO)

    # -- source ----------------------------------------------------------
    def _make_source(self):
        if self._source_factory is not None:
            _log_voice("listener_source", {
                "kind": "factory",
                "command": "",
            })
            return self._source_factory()
        from .voice import StreamingAudioChunkSource
        cmd = (os.environ.get("OPENSKYDIVE_RECORD_STREAM_CMD", "") or "").strip()
        if cmd:
            try:
                argv = shlex.split(cmd)
            except ValueError:
                argv = []
            if argv:
                _log_voice("listener_source", {
                    "kind": "stream_cmd",
                    "command": _argv0(argv),
                })
                return StreamingAudioChunkSource(argv)
        if not shutil.which("arecord"):
            _log_voice("listener_source", {
                "kind": "none",
                "command": "",
            })
            return None
        _log_voice("listener_source", {
            "kind": "arecord",
            "command": "arecord",
        })
        return StreamingAudioChunkSource([
            "arecord", "-f", "S16_LE", "-r", "16000", "-c", "1",
            "-t", "raw", "-q", "-"])

    def _set_level(self, level: float) -> None:
        try:
            if not getattr(self._session, "listening_active", False):
                return
            setter = getattr(self._session, "_set_listening", None)
            if setter is not None:
                setter(level)
            else:
                self._session.listening_level = level
        except Exception:
            pass

    # -- thread body -----------------------------------------------------
    def run(self) -> None:
        seg_bytes = max(2, int(_RECORD_RATE * _BYTES_PER_SAMPLE * self._segment_s))
        while not self._stop_event.is_set():
            if not getattr(self._session, "listening_active", False):
                if self.stt_state != "unavailable":
                    self.stt_state = "idle"
                time.sleep(self._poll_s)
                continue
            if self.stt_state in ("idle", "unavailable"):
                self.stt_state = "listening"
            emitted = self._capture(seg_bytes)
            if emitted:
                self._wait_instruction()

    def _capture(self, seg_bytes: int) -> bool:
        """Endpoint utterances with Freefall-style energy VAD until one
        non-empty transcript is emitted (returns True), or listening
        stops/toggles off/EOF (returns False).

        Replaces fixed 3 s segment transcription, which cut users off
        mid-sentence at arbitrary segment boundaries.  Speech opens after
        90 ms above the adaptive noise floor; an utterance closes after
        500 ms of hangover silence (or steady-noise escape / 20 s cap),
        keeping short pauses inside the same request.  Releasing PTT
        flushes the open utterance instead of dropping it.
        """
        from .voice import chunk_level
        from .vad import EnergyVAD
        from .utterance import clean_transcript
        from .early import EarlyTranscriber, early_enabled
        source = self._make_source()
        if source is None:
            message = "no microphone recorder available (arecord)"
            self._log(message)
            _log_voice("recorder_unavailable", {
                "reason": "no_recorder",
                "message": message,
            }, level=logging.WARNING)
            self.stt_state = "unavailable"
            time.sleep(0.5)
            return False
        if not source.start():
            error = str(getattr(source, "error", None) or "recorder failed")
            message = f"recorder failed: {getattr(source, 'error', '?')}"
            self._log(message)
            _log_voice("recorder_error", {
                "status": "error",
                "source": type(source).__name__,
                "error": _safe_log_text(error),
                "message": _safe_log_text(message),
            }, level=logging.WARNING)
            self.stt_state = "error"
            self.last_error = error
            time.sleep(0.5)
            return False
        self._source = source
        self.stt_state = "listening"
        _log_voice("capture_start", {
            "source": type(source).__name__,
            "segment_bytes": seg_bytes,
            "segment_s": self._segment_s,
        }, level=logging.DEBUG)
        # Per-utterance decision cache: repeated identical transcripts
        # within one continuous capture do not re-call the decider.
        decision_cache: dict[str, bool] = {}
        chunk_count = 0
        total_bytes = 0
        last_chunk_log = time.monotonic()
        segment_index = 0
        vad = EnergyVAD(rate=_RECORD_RATE)
        early_enabled_flag = (early_enabled() if self._early is None
                              else bool(self._early))
        early_obj = None
        vad_active = False

        def _take_early():
            nonlocal early_obj
            if early_obj is None:
                return None
            try:
                return early_obj.take()
            except Exception:
                return None
            finally:
                early_obj = None

        def _cancel_early():
            nonlocal early_obj
            if early_obj is not None:
                try:
                    early_obj.cancel()
                except Exception:
                    pass
                early_obj = None

        def handle_utterance(pcm: bytes, early_text: str | None = None) -> bool:
            nonlocal segment_index
            if not pcm:
                return False
            segment_index += 1
            _log_voice("segment_capture", {
                "segment_index": segment_index,
                "segment_bytes": len(pcm),
                "segment_s": self._segment_s,
                "chunks": chunk_count,
                "vad": "energy",
                "t": round(len(pcm) / 2 / _RECORD_RATE, 3),
            }, level=logging.DEBUG)
            self.stt_state = "transcribing"
            transcribe_start = time.perf_counter()
            if early_text is not None:
                text = early_text
            else:
                text = self._stt.transcribe(pcm)
            text = clean_transcript(text or "")
            transcribe_ms = (time.perf_counter()
                             - transcribe_start) * 1000.0
            self.stt_state = "listening"
            _log_voice("segment_transcribed", {
                "segment_index": segment_index,
                "duration_ms": round(transcribe_ms, 3),
                "has_text": bool(text),
                **_text_fields(text, key="transcript"),
            }, level=logging.INFO if text else logging.DEBUG)
            if not text:
                return False
            if not gate_voice_transcript(
                    self._session, text, cache=decision_cache,
                    log=self._log):
                return False
            if self._stop_event.is_set():
                return False
            try:
                self._on_transcript(text)
            except Exception as exc:
                _log_voice("transcript_callback_error", {
                    "error_type": type(exc).__name__,
                    "error": _safe_log_text(
                        f"{type(exc).__name__}: {exc}"),
                    **_text_fields(text, key="transcript"),
                }, level=logging.WARNING)
            return True

        try:
            for chunk in source.chunks():
                if self._stop_event.is_set():
                    return False
                if not getattr(self._session, "listening_active", False):
                    # Push-to-talk release ends the utterance and keeps what
                    # was said up to release; toggling listening off drops an
                    # unfinished buffer (existing toggle semantics).
                    if self._flush_on_release:
                        for ev in vad.flush():
                            et = _take_early()
                            if handle_utterance(ev.pcm, early_text=et):
                                return True
                    _cancel_early()
                    return False
                level = chunk_level(chunk)
                self._set_level(level)
                chunk_count += 1
                total_bytes += len(chunk)
                now = time.monotonic()
                if (chunk_count == 1 or chunk_count % 50 == 0
                        or (now - last_chunk_log) >= 2.0):
                    _log_voice("capture_chunk", {
                        "chunks": chunk_count,
                        "bytes": total_bytes,
                        "level": round(float(level), 4),
                        "buffered_bytes": len(vad.utterance()),
                    }, level=logging.DEBUG)
                    last_chunk_log = now
                events = vad.feed(chunk, emit_speech=False)
                started = any(ev.kind == "start" for ev in events)
                if started:
                    vad_active = True
                    if early_enabled_flag:
                        early_obj = EarlyTranscriber(
                            self._stt, _RECORD_RATE, noise_db=vad.noise_db)
                        try:
                            early_obj.feed(vad.utterance(), vad.utterance)
                        except Exception:
                            _cancel_early()
                elif vad_active and early_obj is not None:
                    try:
                        early_obj.feed(chunk, vad.utterance)
                    except Exception:
                        _cancel_early()
                for ev in events:
                    if ev.kind == "start":
                        _log_voice("vad_start", {
                            "t": round(ev.t, 3),
                            "noise_db": round(float(vad.noise_db), 2),
                            "early": bool(early_enabled_flag),
                        }, level=logging.DEBUG)
                    elif ev.kind == "end":
                        vad_active = False
                        et = _take_early()
                        if handle_utterance(ev.pcm, early_text=et):
                            return True
            # Source EOF: flush a trailing in-progress utterance.
            for ev in vad.flush():
                vad_active = False
                et = _take_early()
                if handle_utterance(ev.pcm, early_text=et):
                    return True
            _cancel_early()
        except Exception as exc:
            message = f"capture error: {exc}"
            self._log(message)
            _log_voice("capture_error", {
                "status": "error",
                "source": type(source).__name__,
                "error_type": type(exc).__name__,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "message": _safe_log_text(message),
                "chunks": chunk_count,
                "bytes": total_bytes,
            }, level=logging.ERROR)
            self.last_error = str(exc)
            self.stt_state = "error"
        finally:
            _cancel_early()
            self._source = None
            try:
                source.close()
            except Exception as exc:
                _log_voice("capture_source_close_error", {
                    "error_type": type(exc).__name__,
                    "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                }, level=logging.WARNING)
            _log_voice("capture_end", {
                "chunks": chunk_count,
                "bytes": total_bytes,
                "segments": segment_index,
                "stt_state": self.stt_state,
            }, level=logging.DEBUG)
        return False

    def _wait_instruction(self) -> None:
        # on_transcript marshals to the Tk thread; wait for the run to
        # start (up to 1.5 s) then finish, unless listening is toggled
        # off while it runs.
        deadline = time.monotonic() + 1.5
        while (not self._stop_event.is_set()
               and getattr(self._session, "listening_active", False)
               and not self._busy() and time.monotonic() < deadline):
            time.sleep(0.02)
        while (not self._stop_event.is_set()
               and getattr(self._session, "listening_active", False)
               and self._busy()):
            time.sleep(0.05)
