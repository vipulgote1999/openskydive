"""Local speech-to-text through the Hex CLI (Hex Parakeet Unified English).

Hex 3.8.1 ships ``hex transcribe --json -- <audio>`` and a selected local
speech model (on the audit host: **Parakeet Unified English**, model id
``parakeet_unified_en``, GGUF under
``~/.local/share/hex/models/parakeet-unified-en-0.6b-Q8_0.gguf``).
This module is the stdlib-only integration point used by OpenSkydive:

* :func:`transcribe` runs ``hex transcribe`` on an audio file, parses the
  versioned JSON reply and returns the transcript text (bounded, redacted,
  clear errors on failure). A structured ``busy`` error is retried a bounded
  number of times before failing.
* :func:`transcribe_pcm` writes raw 16 kHz mono s16le PCM to a temporary
  WAV, calls :func:`transcribe`, and unlinks the WAV in ``finally``
  (completion, failure, timeout, or callback error).
* :func:`is_available` checks for the ``hex`` executable (``HEX_BIN``
  override, then ``PATH``) and a local speech GGUF model
  (``HEX_MODELS_DIR`` override, then ``$XDG_DATA_HOME/hex/models`` or
  ``~/.local/share/hex/models``). Only known Parakeet/speech filenames are
  accepted; VAD and unrelated GGUF files are ignored.

Only transcription is performed: Hex settings, history, vocabulary and
downloaded models are never modified. Audio is sent to the local Hex
process only and is never retained by OpenSkydive (F12).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

from . import logging_utils as _logging_utils
from .redact import redact

DEFAULT_TIMEOUT = 30.0
DEFAULT_BUSY_RETRIES = 2
DEFAULT_BUSY_BACKOFF = 0.2
_ERROR_DETAIL_LIMIT = 300
DEFAULT_MODEL_ID = "parakeet_unified_en"
DEFAULT_MODEL_NAME = "Parakeet Unified English"
DEFAULT_MODEL_FILE = "parakeet-unified-en-0.6b-Q8_0.gguf"
_SPEECH_MODEL_PREFIXES = ("parakeet", "whisper", "speech")

# Discovery helpers are polled by the GUI (many times per second). Log only
# when the resolved discovery state changes, and keep the last signature per
# logging session so a fresh configure_logging() still records the result.
_DISCOVERY_LOG_LOCK = threading.Lock()
_LAST_DISCOVERY_LOGS: dict[str, tuple[object, tuple]] = {}


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _log_stt_event(event: str, data: dict | None = None, *,
                   level: int = logging.DEBUG) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "stt", event, data or {}, level=level, component="hex_stt")
    except Exception:
        pass


def _log_stt_event_on_change(event: str, sig: tuple,
                              data_factory, *,
                              level: int = logging.DEBUG) -> None:
    """Emit an STT discovery event only when its state signature changes."""
    global _LAST_DISCOVERY_LOGS
    if not _logging_active():
        return
    try:
        state = _logging_utils.get_logging_state()
    except Exception:
        state = None
    with _DISCOVERY_LOG_LOCK:
        previous = _LAST_DISCOVERY_LOGS.get(event)
        if previous is not None and previous[0] is state and previous[1] == sig:
            return
        _LAST_DISCOVERY_LOGS[event] = (state, sig)
    try:
        data = data_factory()
    except Exception:
        return
    _log_stt_event(event, data, level=level)


def _log_attempt(*, model: str, language: str, timeout: float,
                 audio_meta: dict, response: dict, duration_ms: float,
                 status: str, error: str | None, attempt: int,
                 attempts: int, extra: dict | None = None) -> None:
    if not _logging_active():
        return
    try:
        extra_fields = {"attempt": attempt, "attempts": attempts}
        if extra:
            extra_fields.update(extra)
        _logging_utils.log_model_call(
            "stt.hex",
            model=model,
            backend="hex",
            endpoint="local:hex transcribe",
            request={
                "model": model,
                "language": language,
                "timeout": timeout,
                "audio": audio_meta,
            },
            response=response,
            duration_ms=duration_ms,
            status=status,
            error=error,
            extra=extra_fields,
        )
    except Exception:
        pass


def _audio_metadata(path: Path) -> dict:
    meta: dict = {"name": path.name}
    try:
        meta["bytes"] = path.stat().st_size
    except OSError:
        pass
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        meta["sha256"] = digest.hexdigest()
    except OSError:
        pass
    return meta


def _resolve_exe(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if os.path.sep in value or value.startswith("~"):
        path = Path(value).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    return shutil.which(value)


def find_hex() -> str | None:
    """Locate the Hex CLI: ``HEX_BIN`` override first, then ``PATH``."""
    override = os.environ.get("HEX_BIN", "").strip()
    if override:
        exe = _resolve_exe(override)
        source = "env"
    else:
        exe = shutil.which("hex")
        source = "path"
    _log_stt_event_on_change(
        "hex_discovery",
        (source, exe),
        lambda: {
            "source": source,
            "found": exe is not None,
            "path": _redact_bounded(exe, 300) if exe else None,
        },
        level=logging.DEBUG,
    )
    return exe


def models_dir() -> Path:
    """Directory holding Hex's downloaded GGUF models."""
    override = os.environ.get("HEX_MODELS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = (Path(data_home).expanduser() if data_home
            else Path.home() / ".local" / "share")
    return base / "hex" / "models"


def _is_speech_model_name(name: str) -> bool:
    lower = name.lower()
    if "vad" in lower or lower.startswith("silero"):
        return False
    return lower.startswith(_SPEECH_MODEL_PREFIXES)


def local_model_file() -> Path | None:
    """Return the selected local speech GGUF if one is present.

    Prefers the default Parakeet Unified English file, then accepts other
    speech-recognition GGUFs whose filename starts with a known speech
    prefix (``parakeet``, ``whisper``, or ``speech``). VAD models and
    unrelated GGUF files are ignored; this avoids claiming availability
    for arbitrary models a local Hex build may not support.
    """
    directory = models_dir()
    preferred = directory / DEFAULT_MODEL_FILE
    result = None
    is_default = False
    try:
        if preferred.is_file():
            result = preferred
            is_default = True
        else:
            candidates = sorted(
                p for p in directory.glob("*.gguf")
                if p.is_file() and _is_speech_model_name(p.name))
            result = candidates[0] if candidates else None
    except OSError as exc:
        _log_stt_event_on_change(
            "model_discovery",
            ("error", str(exc)),
            lambda: {
                "found": False,
                "path": None,
                "default": False,
                "error": _redact_bounded(exc, 300),
            },
            level=logging.DEBUG,
        )
        return None
    result_text = str(result) if result is not None else None
    _log_stt_event_on_change(
        "model_discovery",
        ("found", result_text, is_default),
        lambda: {
            "found": result is not None,
            "path": _redact_bounded(result, 300) if result is not None else None,
            "default": is_default,
        },
        level=logging.DEBUG,
    )
    return result


def is_available() -> bool:
    """True when the Hex CLI and a local speech model are installed."""
    hex_ok = find_hex() is not None
    model_ok = local_model_file() is not None
    available = hex_ok and model_ok
    _log_stt_event_on_change(
        "availability",
        (available, hex_ok, model_ok),
        lambda: {
            "available": available,
            "hex_found": hex_ok,
            "model_found": model_ok,
        },
        level=logging.DEBUG,
    )
    return available


def backend_label() -> str:
    """Human-readable backend description for CLI/GUI notices."""
    model = os.environ.get("HEX_STT_MODEL", "").strip()
    model_name = model or DEFAULT_MODEL_NAME
    return f"Hex {model_name} via local `hex transcribe`"


def build_command(hex_bin: str, audio: Path, model: str = "",
                  language: str = "") -> list[str]:
    cmd = [hex_bin, "transcribe", "--json"]
    if model:
        cmd += ["--model", model]
    if language:
        cmd += ["--language", language]
    # `--` keeps paths that start with '-' from being parsed as options.
    cmd += ["--", str(audio)]
    return cmd


def resolve_timeout(timeout: float | None = None,
                    default: float = DEFAULT_TIMEOUT) -> float:
    """Resolve the Hex timeout from an argument or env, with a safe default.

    ``OPENSKYDIVE_HEX_TIMEOUT`` (seconds, positive float) overrides the
    default when no explicit ``timeout`` argument is supplied.
    """
    if timeout is not None:
        return float(timeout)
    raw = os.environ.get("OPENSKYDIVE_HEX_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return float(default)


def _redact_bounded(value, limit: int = _ERROR_DETAIL_LIMIT) -> str:
    text = redact(str(value)).strip()
    if len(text) > limit:
        return text[:limit]
    return text


def transcribe(audio: str | os.PathLike[str], hex_bin: str | None = None,
               model: str = "", language: str = "",
               timeout: float | None = None,
               busy_retries: int = DEFAULT_BUSY_RETRIES,
               busy_backoff: float = DEFAULT_BUSY_BACKOFF,
               sleep=None) -> str:
    """Transcribe an audio file with Hex and return the transcript text.

    Uses the model selected in Hex by default; pass ``model`` or set
    ``HEX_STT_MODEL`` to override (e.g. ``parakeet_unified_en``).

    Timeout defaults to :data:`DEFAULT_TIMEOUT` (seconds) and can be set
    via ``timeout`` or ``OPENSKYDIVE_HEX_TIMEOUT``. A structured ``busy``
    error is retried ``busy_retries`` times (default 2, ~3 total attempts)
    with ``busy_backoff`` seconds between attempts; any other error fails
    immediately. Error messages are redacted and bounded.
    """
    path = Path(audio).expanduser()
    if not path.is_file():
        error = f"audio file not found: {audio}"
        _log_stt_event(
            "transcribe_preflight_error",
            {"error": _redact_bounded(error, 300), "audio_name": path.name},
            level=logging.WARNING,
        )
        raise RuntimeError(error)
    if hex_bin:
        exe = _resolve_exe(hex_bin)
        if exe is None:
            error = f"hex CLI not found: {hex_bin}"
            _log_stt_event(
                "transcribe_preflight_error",
                {"error": _redact_bounded(error, 300)},
                level=logging.WARNING,
            )
            raise RuntimeError(error)
    else:
        exe = find_hex()
        if not exe:
            error = (
                "hex CLI not found (install Hex or put `hex` on PATH; "
                "set HEX_BIN to override)")
            _log_stt_event(
                "transcribe_preflight_error",
                {"error": error},
                level=logging.WARNING,
            )
            raise RuntimeError(error)
    if not model:
        model = os.environ.get("HEX_STT_MODEL", "").strip()
    timeout = resolve_timeout(timeout)
    retries = max(0, int(busy_retries))
    attempts = retries + 1
    _sleep = sleep if sleep is not None else time.sleep
    cmd = build_command(exe, path, model=model, language=language)
    log_model = model or DEFAULT_MODEL_ID
    audio_meta = _audio_metadata(path)
    _log_stt_event(
        "model_selected",
        {
            "model": log_model,
            "language": language or "",
            "timeout": timeout,
            "busy_retries": retries,
            "audio": audio_meta,
        },
        level=logging.DEBUG,
    )

    for attempt in range(attempts):
        started = time.monotonic()
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
                check=False)
        except FileNotFoundError as exc:
            duration_ms = round((time.monotonic() - started) * 1000.0, 3)
            message = _redact_bounded(str(exc), 300)
            _log_attempt(
                model=log_model, language=language, timeout=timeout,
                audio_meta=audio_meta,
                response={"status": "error", "code": "exec-not-found",
                          "message": message},
                duration_ms=duration_ms, status="error",
                error=f"could not run hex CLI: {message}",
                attempt=attempt + 1, attempts=attempts)
            raise RuntimeError(f"could not run hex CLI {exe!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            duration_ms = round((time.monotonic() - started) * 1000.0, 3)
            error = f"hex transcribe timed out after {timeout:g} s"
            _log_attempt(
                model=log_model, language=language, timeout=timeout,
                audio_meta=audio_meta,
                response={"status": "error", "code": "timeout",
                          "message": error},
                duration_ms=duration_ms, status="timeout", error=error,
                attempt=attempt + 1, attempts=attempts)
            raise RuntimeError(error) from exc
        except OSError as exc:
            duration_ms = round((time.monotonic() - started) * 1000.0, 3)
            message = _redact_bounded(str(exc), 300)
            _log_attempt(
                model=log_model, language=language, timeout=timeout,
                audio_meta=audio_meta,
                response={"status": "error", "code": "exec-error",
                          "message": message},
                duration_ms=duration_ms, status="error",
                error=f"could not run hex CLI: {message}",
                attempt=attempt + 1, attempts=attempts)
            raise RuntimeError(f"could not run hex CLI {exe!r}: {exc}") from exc

        duration_ms = round((time.monotonic() - started) * 1000.0, 3)
        stdout = (result.stdout or "").strip()
        data = None
        if stdout:
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError:
                data = None
        if isinstance(data, dict):
            status = data.get("status")
            if status == "transcript":
                transcript = str(data.get("text") or "").strip()
                _log_attempt(
                    model=log_model, language=language, timeout=timeout,
                    audio_meta=audio_meta,
                    response={
                        "status": "transcript",
                        "text": transcript,
                        "version": data.get("version"),
                    },
                    duration_ms=duration_ms, status="ok", error=None,
                    attempt=attempt + 1, attempts=attempts)
                return transcript
            if status == "error":
                code = str(data.get("code") or "error")
                message = data.get("message") or stdout
                message_bounded = _redact_bounded(message, 300)
                code_bounded = _redact_bounded(code, 80)
                if code == "busy":
                    _log_attempt(
                        model=log_model, language=language, timeout=timeout,
                        audio_meta=audio_meta,
                        response={
                            "status": "error",
                            "code": code_bounded,
                            "message": message_bounded,
                        },
                        duration_ms=duration_ms, status="busy",
                        error=f"busy: {message_bounded}",
                        attempt=attempt + 1, attempts=attempts,
                        extra={"retrying": attempt + 1 < attempts,
                               "busy_retries": retries})
                    if attempt + 1 < attempts:
                        _sleep(busy_backoff)
                        continue
                    raise RuntimeError(
                        "hex transcribe failed (busy after "
                        f"{attempts} attempts): "
                        f"{message_bounded}")
                _log_attempt(
                    model=log_model, language=language, timeout=timeout,
                    audio_meta=audio_meta,
                    response={
                        "status": "error",
                        "code": code_bounded,
                        "message": message_bounded,
                    },
                    duration_ms=duration_ms, status="error",
                    error=f"{code_bounded}: {message_bounded}",
                    attempt=attempt + 1, attempts=attempts)
                raise RuntimeError(
                    f"hex transcribe failed ({code_bounded}): "
                    f"{message_bounded}")
        raw_detail = ((result.stderr or "").strip() or stdout)
        if raw_detail:
            detail_bounded = _redact_bounded(raw_detail, 300)
            _log_attempt(
                model=log_model, language=language, timeout=timeout,
                audio_meta=audio_meta,
                response={
                    "status": "error",
                    "code": "exit",
                    "exit_code": result.returncode,
                    "message": detail_bounded,
                },
                duration_ms=duration_ms, status="error",
                error=f"exit code {result.returncode}: {detail_bounded}",
                attempt=attempt + 1, attempts=attempts)
            raise RuntimeError(
                f"hex transcribe failed (exit code {result.returncode}): "
                f"{detail_bounded}")
        error = f"hex transcribe failed (exit code {result.returncode})"
        _log_attempt(
            model=log_model, language=language, timeout=timeout,
            audio_meta=audio_meta,
            response={
                "status": "error",
                "code": "exit",
                "exit_code": result.returncode,
                "message": "",
            },
            duration_ms=duration_ms, status="error", error=error,
            attempt=attempt + 1, attempts=attempts)
        raise RuntimeError(error)
    raise RuntimeError("hex transcribe failed: busy retry loop exhausted")


def pcm_to_wav(pcm: bytes, path: str | os.PathLike[str], *,
               rate: int = 16000, channels: int = 1,
               sample_width: int = 2) -> None:
    """Write raw little-endian PCM bytes as a WAV file at ``path``."""
    data = pcm[:len(pcm) // sample_width * sample_width]
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(rate)
        wav.writeframes(data)


def transcribe_pcm(pcm: bytes, *, rate: int = 16000, channels: int = 1,
                   hex_bin: str | None = None, model: str = "",
                   language: str = "", timeout: float | None = None,
                   on_temp_path=None) -> str:
    """Transcribe raw s16le mono PCM; the temp WAV is always deleted."""
    if not pcm:
        return ""
    fd, path = tempfile.mkstemp(prefix="openskydive-stt-", suffix=".wav")
    os.close(fd)
    _log_stt_event(
        "temp_audio",
        {
            "temp_path": path,
            "temp_name": Path(path).name,
            "pcm_bytes": len(pcm),
            "rate": rate,
            "channels": channels,
        },
        level=logging.DEBUG,
    )
    try:
        if on_temp_path is not None:
            on_temp_path(path)
        pcm_to_wav(pcm, path, rate=rate, channels=channels)
        return transcribe(path, hex_bin=hex_bin, model=model,
                          language=language, timeout=timeout)
    finally:
        removed = False
        cleanup_error = None
        try:
            os.unlink(path)  # audio is never retained
            removed = True
        except OSError as exc:
            cleanup_error = _redact_bounded(exc, 300)
        _log_stt_event(
            "temp_audio_cleanup",
            {
                "temp_path": path,
                "temp_name": Path(path).name,
                "removed": removed,
                "error": cleanup_error,
            },
            level=logging.DEBUG,
        )
