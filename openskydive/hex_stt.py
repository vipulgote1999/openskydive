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

import json
import os
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from .redact import redact

DEFAULT_TIMEOUT = 30.0
DEFAULT_BUSY_RETRIES = 2
DEFAULT_BUSY_BACKOFF = 0.2
_ERROR_DETAIL_LIMIT = 300
DEFAULT_MODEL_ID = "parakeet_unified_en"
DEFAULT_MODEL_NAME = "Parakeet Unified English"
DEFAULT_MODEL_FILE = "parakeet-unified-en-0.6b-Q8_0.gguf"
_SPEECH_MODEL_PREFIXES = ("parakeet", "whisper", "speech")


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
        return _resolve_exe(override)
    return shutil.which("hex")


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
    try:
        if preferred.is_file():
            return preferred
        candidates = sorted(
            p for p in directory.glob("*.gguf")
            if p.is_file() and _is_speech_model_name(p.name))
    except OSError:
        return None
    return candidates[0] if candidates else None


def is_available() -> bool:
    """True when the Hex CLI and a local speech model are installed."""
    return find_hex() is not None and local_model_file() is not None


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
        raise RuntimeError(f"audio file not found: {audio}")
    if hex_bin:
        exe = _resolve_exe(hex_bin)
        if exe is None:
            raise RuntimeError(f"hex CLI not found: {hex_bin}")
    else:
        exe = find_hex()
        if not exe:
            raise RuntimeError(
                "hex CLI not found (install Hex or put `hex` on PATH; "
                "set HEX_BIN to override)")
    if not model:
        model = os.environ.get("HEX_STT_MODEL", "").strip()
    timeout = resolve_timeout(timeout)
    retries = max(0, int(busy_retries))
    attempts = retries + 1
    _sleep = sleep if sleep is not None else time.sleep
    cmd = build_command(exe, path, model=model, language=language)

    for attempt in range(attempts):
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
                check=False)
        except FileNotFoundError as exc:
            raise RuntimeError(f"could not run hex CLI {exe!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"hex transcribe timed out after {timeout:g} s") from exc
        except OSError as exc:
            raise RuntimeError(f"could not run hex CLI {exe!r}: {exc}") from exc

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
                return str(data.get("text") or "").strip()
            if status == "error":
                code = str(data.get("code") or "error")
                message = data.get("message") or stdout
                if code == "busy":
                    if attempt + 1 < attempts:
                        _sleep(busy_backoff)
                        continue
                    raise RuntimeError(
                        "hex transcribe failed (busy after "
                        f"{attempts} attempts): "
                        f"{_redact_bounded(message)}")
                raise RuntimeError(
                    f"hex transcribe failed ({_redact_bounded(code, 80)}): "
                    f"{_redact_bounded(message)}")
        raw_detail = ((result.stderr or "").strip() or stdout)
        if raw_detail:
            raise RuntimeError(
                f"hex transcribe failed (exit code {result.returncode}): "
                f"{_redact_bounded(raw_detail)}")
        raise RuntimeError(
            f"hex transcribe failed (exit code {result.returncode})")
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
    try:
        if on_temp_path is not None:
            on_temp_path(path)
        pcm_to_wav(pcm, path, rate=rate, channels=channels)
        return transcribe(path, hex_bin=hex_bin, model=model,
                          language=language, timeout=timeout)
    finally:
        try:
            os.unlink(path)  # audio is never retained
        except OSError:
            pass
