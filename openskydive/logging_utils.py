"""Structured development logging and telemetry for OpenSkydive.

This module is deliberately standard-library only and side-effect free on
import: no log directories or files are created until :func:`configure_logging`
is called (normally from a CLI entrypoint).  Once configured it maintains two
rotating files in a private per-user log directory:

``openskydive.log``
    Human-readable text log (default 16 MiB x 5 backups).
``events.jsonl``
    One JSON object per line with a stable envelope for structured analysis
    (default 64 MiB x 5 backups).

The API is safe to call from any thread and from asyncio tasks.  All payloads
are redacted and sanitized before they reach disk or the console; callers may
register additional secrets with :func:`remember_secret`.  Logging failures
never propagate to the caller: an unwritable directory produces a single
stderr warning and disables file logging, and a runtime write error is
swallowed after one warning.
"""

from __future__ import annotations

import atexit
import base64
import contextvars
import copy
import dataclasses
import datetime as _dt
import hashlib
import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import redact as _redact_mod

MARK = _redact_mod.MARK
MAX_SCAN = _redact_mod.MAX_SCAN

__all__ = [
    "LoggingState",
    "MARK",
    "bodies_enabled",
    "configure_logging",
    "default_log_dir",
    "get_logger",
    "get_logging_state",
    "install_exception_hooks",
    "log_context",
    "log_decision",
    "log_event",
    "log_exception",
    "log_model_call",
    "new_call_id",
    "redact",
    "remember_secret",
    "sanitize",
    "sanitize_payload",
    "set_bodies_enabled",
    "shutdown_logging",
    "snapshot_context",
]

# ---------------------------------------------------------------------------
# Defaults and process-wide state

DEFAULT_TEXT_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_JSONL_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_BACKUPS = 5

_STANDARD_CONTEXT_KEYS = (
    "session_id",
    "run_id",
    "turn_id",
    "instruction_id",
    "call_id",
    "step",
)

_logger_name = "openskydive"


@dataclasses.dataclass
class LoggingState:
    """Result of :func:`configure_logging`.

    ``enabled`` is false when the log directory/files could not be opened (for
    example because a parent path is a regular file or permissions deny
    access).  Console logging still follows ``console_level`` in that case,
    and the failure warning has already been written once to stderr.
    """

    log_dir: Path
    text_path: Path
    jsonl_path: Path
    enabled: bool
    bodies: bool
    level: int = logging.DEBUG
    console_level: int = logging.WARNING


_state: LoggingState | None = None
_configured_signature: tuple[Any, ...] | None = None
_handlers: list[logging.Handler] = []
_state_lock = threading.RLock()
_runtime_warning_emitted = False
_shutdown_registered = False

# Context correlation: a single dict ContextVar is copied automatically into
# asyncio tasks and can be snapshotted for worker threads.
_context_var: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "openskydive_log_context", default={}
)

_seq_lock = threading.Lock()
_seq = 0
_log_lock = threading.RLock()  # keeps seq order and text/jsonl writes aligned


def _next_seq() -> int:
    global _seq
    with _seq_lock:
        _seq += 1
        return _seq


# ---------------------------------------------------------------------------
# Secrets and redaction


_secret_lock = threading.Lock()
_remembered_secrets: set[str] = set()


_MIN_REMEMBERED_SECRET_LEN = 8


def remember_secret(value: Any) -> None:
    """Remember a secret value so it is scrubbed from future logged data.

    The value itself is never logged.  Non-string values are ignored; empty
    and very short values are ignored too, so placeholders such as ``"k"``
    cannot turn ordinary log text into redacted gibberish.  Remembering the
    same value twice is harmless.
    """

    if isinstance(value, str) and len(value) >= _MIN_REMEMBERED_SECRET_LEN:
        with _secret_lock:
            _remembered_secrets.add(value)


def _remembered_secrets_snapshot() -> tuple[str, ...]:
    with _secret_lock:
        return tuple(_remembered_secrets)


def _normalize_extra_secrets(extra: Any) -> tuple[str, ...]:
    if extra is None:
        return ()
    if isinstance(extra, str):
        values = (extra,)
    else:
        try:
            values = tuple(extra)
        except TypeError:
            values = (extra,)
    return tuple(v for v in values if isinstance(v, str) and v)


def _replace_known_secrets(text: str, extra_secrets: Any) -> str:
    """Replace every remembered/configured/extra secret in the whole *text*."""

    candidates: set[str] = set(_remembered_secrets_snapshot())
    try:
        candidates.update(_redact_mod.configured_secrets())
    except Exception:
        pass
    candidates.update(_normalize_extra_secrets(extra_secrets))
    if not candidates:
        return text
    for value in sorted(candidates, key=lambda item: (-len(item), item)):
        if value and value in text:
            text = text.replace(value, MARK)
    return text


def redact(
    text: str,
    extra_secrets: Any = (),
    *,
    extra: Any = None,
) -> str:
    """Redact credentials from *text* without truncating long input.

    This wraps :func:`openskydive.redact.redact`, which only scans its first
    64 KiB and truncates the remainder.  Here the full string is preserved:
    known secret values are replaced everywhere and the remaining credential
    patterns are applied in bounded chunks so large prompt/response bodies are
    cleaned in full and stay intact.

    ``extra`` is accepted as an alias keyword for ``extra_secrets`` and both
    are merged when given.
    """

    if not isinstance(text, str) or not text:
        return text
    extra_values = _normalize_extra_secrets(extra_secrets)
    if extra is not None:
        extra_values += _normalize_extra_secrets(extra)
    try:
        text = _replace_known_secrets(text, extra_values)
        if len(text) <= MAX_SCAN:
            return _redact_mod.redact(text, extra_values)
        chunk_size = max(1024, MAX_SCAN // 2)
        pieces: list[str] = []
        n = len(text)
        i = 0
        # Split at whitespace/punctuation when possible so credential-shaped
        # tokens do not straddle a chunk boundary.
        boundary_chars = " \t\r\n\"',;<>()[]{}&=:"
        while i < n:
            end = min(n, i + chunk_size)
            if end < n:
                cut = -1
                for ch in boundary_chars:
                    pos = text.rfind(ch, i, end)
                    if pos > cut:
                        cut = pos
                if cut > i + (chunk_size // 4):
                    end = cut + 1
            pieces.append(_redact_mod.redact(text[i:end], extra_values))
            i = end
        return "".join(pieces)
    except Exception:
        # Redaction must never break logging.  At minimum strip remembered
        # secrets directly if a regex path ever fails unexpectedly.
        try:
            return _replace_known_secrets(text, extra_values)
        except Exception:
            return text


# ---------------------------------------------------------------------------
# Payload sanitization


_SENSITIVE_NORMALIZED = {
    "authorization",
    "proxy_authorization",
    "api_key",
    "apikey",
    "x_api_key",
    "x_goog_api_key",
    "x_google_api_key",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "session_token",
    "bearer_token",
    "password",
    "passwd",
    "passphrase",
    "secret",
    "client_secret",
    "secret_key",
    "private_key",
    "cookie",
    "set_cookie",
    "credentials",
    "auth",
}

_SENSITIVE_SUBSTRINGS = (
    "api_key",
    "apikey",
    "authorization",
    "password",
    "passwd",
    "passphrase",
    "client_secret",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "session_token",
    "private_key",
    "secret_key",
    "bearer",
    "cookie",
)

_RAW_BASE64_KEYS = {
    "b64_json",
    "base64",
    "image_base64",
    "audio_base64",
    "file_base64",
    "image_data",
    "audio_data",
    "file_data",
    "raw_data",
    "data_url",
}

_BINARY_CONTAINER_KEYS = {
    "input_audio",
    "image",
    "audio",
    "file",
    "file_data",
    "inline_data",
}

_DATA_URL_RE = re.compile(
    r"data:([A-Za-z0-9][A-Za-z0-9.+/-]*);base64,([A-Za-z0-9+/=_-]+)",
    re.I,
)
_BASE64_FULL_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_MAX_DEPTH = 24
_MAX_ITEMS = 2000
_MAX_REPR = 1000


def _normalize_key(key: Any) -> str:
    text = str(key).strip().lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _is_sensitive_key(key: Any) -> bool:
    norm = _normalize_key(key)
    if not norm:
        return False
    if norm in _SENSITIVE_NORMALIZED:
        return True
    compact = norm.replace("_", "")
    if compact in {
        "authorization",
        "proxyauthorization",
        "apikey",
        "xapikey",
        "xgogapikey",
        "xgoogleapikey",
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authtoken",
        "sessiontoken",
        "bearertoken",
        "password",
        "passwd",
        "passphrase",
        "secret",
        "clientsecret",
        "secretkey",
        "privatekey",
        "cookie",
        "setcookie",
        "credentials",
        "auth",
    }:
        return True
    if any(part in norm for part in _SENSITIVE_SUBSTRINGS):
        return True
    if (
        norm.endswith("_secret")
        or norm.endswith("_token")
        or norm.endswith("_password")
        or norm.endswith("_passwd")
        or norm.endswith("_passphrase")
        or norm.startswith("secret_")
    ):
        return True
    # e.g. x-goog-api-key, apiKey, clientSecret already covered by compact
    return False


def _guess_mime(hint: Any = None, format_hint: Any = None) -> str:
    for value in (hint, format_hint):
        if isinstance(value, str) and value.strip():
            clean = value.strip().lower()
            if "/" in clean:
                if clean.endswith("/*"):
                    continue
                return clean
            if clean in {"png", "jpeg", "jpg", "gif", "webp", "bmp", "tiff"}:
                return "image/" + ("jpeg" if clean == "jpg" else clean)
            if clean in {"wav", "mp3", "ogg", "opus", "flac", "m4a", "aac"}:
                return "audio/" + clean
            if clean == "webm":
                return "audio/webm"
            if clean in {"image", "audio", "file", "application"}:
                continue
            return "application/" + clean
    return "application/octet-stream"


def _blob_metadata(payload_bytes: bytes, mime: str) -> dict[str, Any]:
    return {
        "omitted": True,
        "mime": mime,
        "bytes": len(payload_bytes),
        "sha256": hashlib.sha256(payload_bytes).hexdigest(),
    }


def _base64_metadata(payload: str, mime: str) -> dict[str, Any]:
    compact = "".join(payload.split())
    computed_len = (len(compact) * 3) // 4
    trailing = compact[-2:]
    computed_len -= trailing.count("=")
    if computed_len < 0:
        computed_len = 0
    try:
        padded = compact + "=" * (-len(compact) % 4)
        decoded = base64.b64decode(padded, validate=False)
        byte_len = len(decoded)
        digest = hashlib.sha256(decoded).hexdigest()
    except Exception:
        try:
            raw = compact.encode("ascii", "ignore")
            byte_len = computed_len
            digest = hashlib.sha256(raw).hexdigest()
        except Exception:
            byte_len = computed_len
            digest = hashlib.sha256(b"").hexdigest()
    return {
        "omitted": True,
        "mime": mime,
        "bytes": byte_len,
        "sha256": digest,
    }


def _bytes_metadata(value: bytes | bytearray | memoryview) -> dict[str, Any]:
    raw = bytes(value)
    return _blob_metadata(raw, "application/octet-stream")


def _sanitize_string(
    value: str,
    extra_secrets: Any,
    *,
    force_base64_mime: str | None = None,
) -> Any:
    if force_base64_mime is not None:
        compact = "".join(value.split())
        if compact and _BASE64_FULL_RE.match(compact):
            return _base64_metadata(compact, force_base64_mime)
        return redact(value, extra_secrets)

    stripped = value.strip()
    full = _DATA_URL_RE.fullmatch(stripped)
    if full:
        mime = full.group(1).lower()
        return _base64_metadata(full.group(2), mime)

    if "data:" in value and ";base64," in value:
        def _replace(match: re.Match[str]) -> str:
            meta = _base64_metadata(match.group(2), match.group(1).lower())
            return (
                f"[omitted binary mime={meta['mime']} bytes={meta['bytes']} "
                f"sha256={meta['sha256']}]"
            )

        value = _DATA_URL_RE.sub(_replace, value)

    return redact(value, extra_secrets)


def _safe_repr(obj: Any) -> str:
    try:
        text = repr(obj)
    except Exception:
        text = f"<unrepresentable {type(obj).__name__}>"
    if len(text) > _MAX_REPR:
        text = text[: _MAX_REPR - 15] + "...[truncated]"
    return text


def _sanitize_value(
    obj: Any,
    extra_secrets: Any,
    *,
    depth: int,
    seen: set[int],
    force_base64_mime: str | None = None,
    mime_hint: str | None = None,
) -> Any:
    if depth > _MAX_DEPTH:
        return "[max-depth]"

    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return str(obj)
        return obj
    if isinstance(obj, str):
        return _sanitize_string(
            obj, extra_secrets, force_base64_mime=force_base64_mime
        )
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return _bytes_metadata(obj)
    if isinstance(obj, Path):
        return redact(str(obj), extra_secrets)
    if isinstance(obj, (_dt.datetime, _dt.date, _dt.time)):
        try:
            return obj.isoformat()
        except Exception:
            return _safe_repr(obj)

    if isinstance(obj, Mapping):
        obj_id = id(obj)
        if obj_id in seen:
            return "[circular]"
        seen.add(obj_id)
        try:
            # Sibling metadata tells us whether a generic "data" key is an
            # inline base64 audio/image/file payload.
            format_hint = None
            mime_value = None
            type_value = None
            for meta_key in ("format", "mime_type", "mimeType", "mime", "content_type"):
                val = obj.get(meta_key)  # type: ignore[union-attr]
                if isinstance(val, str):
                    format_hint = val
                    break
            for meta_key in ("mime_type", "mimeType", "mime", "content_type"):
                val = obj.get(meta_key)  # type: ignore[union-attr]
                if isinstance(val, str):
                    mime_value = val
                    break
            type_val = obj.get("type") if hasattr(obj, "get") else None
            if isinstance(type_val, str):
                type_value = type_val.lower()

            result: dict[str, Any] = {}
            for raw_key, raw_val in obj.items():
                key_str = raw_key if isinstance(raw_key, str) else _safe_repr(raw_key)
                if len(key_str) > 200:
                    key_str = key_str[:200] + "..."
                if _is_sensitive_key(key_str):
                    result[key_str] = MARK
                    continue
                norm_key = _normalize_key(key_str)
                child_force_mime = None
                child_mime_hint = mime_hint

                if isinstance(raw_val, str):
                    if norm_key in _RAW_BASE64_KEYS:
                        child_force_mime = _guess_mime(mime_hint, format_hint)
                    elif (
                        norm_key == "data"
                        and (
                            mime_hint is not None
                            or format_hint is not None
                            or type_value in {"image", "audio", "file"}
                        )
                    ):
                        child_force_mime = _guess_mime(
                            mime_value, format_hint or mime_hint
                        )
                    elif (
                        norm_key in {"image", "audio", "file"}
                        and len(raw_val) >= 128
                        and _BASE64_FULL_RE.match(raw_val.strip())
                    ):
                        child_force_mime = _guess_mime(
                            norm_key, format_hint or mime_value
                        )
                elif isinstance(raw_val, Mapping) and (
                    norm_key in _BINARY_CONTAINER_KEYS
                    or norm_key == "image_url"
                ):
                    if norm_key == "image_url":
                        child_mime_hint = "image/*"
                    elif norm_key == "input_audio":
                        child_mime_hint = _guess_mime(format_hint)
                    elif norm_key in {"image", "audio", "file"}:
                        child_mime_hint = _guess_mime(format_hint or mime_value)
                    else:
                        child_mime_hint = _guess_mime(format_hint or mime_value)

                result[key_str] = _sanitize_value(
                    raw_val,
                    extra_secrets,
                    depth=depth + 1,
                    seen=seen,
                    force_base64_mime=child_force_mime,
                    mime_hint=child_mime_hint,
                )
            return result
        finally:
            seen.discard(obj_id)

    if isinstance(obj, (list, tuple, set, frozenset)):
        obj_id = id(obj)
        if obj_id in seen:
            return "[circular]"
        seen.add(obj_id)
        try:
            items = list(obj)
            out: list[Any] = []
            for idx, item in enumerate(items):
                if idx >= _MAX_ITEMS:
                    out.append(f"[truncated {len(items) - _MAX_ITEMS} items]")
                    break
                out.append(
                    _sanitize_value(
                        item,
                        extra_secrets,
                        depth=depth + 1,
                        seen=seen,
                        mime_hint=mime_hint,
                    )
                )
            return out
        finally:
            seen.discard(obj_id)

    if isinstance(obj, BaseException):
        return redact(
            f"{type(obj).__name__}: {obj}",
            extra_secrets,
        )
    return redact(_safe_repr(obj), extra_secrets)


def sanitize_payload(obj: Any, extra_secrets: Any = ()) -> Any:
    """Return a JSON-safe, redacted copy of *obj*.

    * Dict keys that look like credentials (``authorization``, ``api_key``,
      ``token``, ``password``, ``client_secret``, ``cookie``, ...) become
      ``"[redacted]"`` regardless of their value.
    * All other strings are passed through :func:`redact` with remembered,
      environment-configured and *extra_secrets* values.
    * Binary data URLs, raw base64 image/audio/file fields and bytes-like
      objects are replaced by ``{"omitted": True, "mime": ..., "bytes": ...,
      "sha256": ...}`` metadata.
    * Arbitrary non-JSON objects become bounded, redacted ``repr`` strings.
      Cycles and very deep/wide containers are safely abbreviated.
    """

    try:
        extras = _normalize_extra_secrets(extra_secrets)
        return _sanitize_value(obj, extras, depth=0, seen=set())
    except Exception:
        try:
            return redact(_safe_repr(obj), extra_secrets)
        except Exception:
            return "<unserializable>"


# ``sanitize`` is a short alias used by some callers.
def sanitize(obj: Any, extra_secrets: Any = ()) -> Any:
    """Alias for :func:`sanitize_payload`."""

    return sanitize_payload(obj, extra_secrets)


# ---------------------------------------------------------------------------
# Filesystem setup and handlers


def default_log_dir() -> Path:
    """Resolve the default per-user log directory without creating it."""

    env_dir = os.environ.get("OPENSKYDIVE_LOG_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser() / "openskydive" / "logs"
    return Path.home() / ".local" / "state" / "openskydive" / "logs"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise NotADirectoryError(f"log path is not a directory: {path}")
    try:
        os.chmod(path, 0o700)
    except OSError:
        # Let the subsequent file open decide whether logging is usable.
        pass


class _SecureRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that creates files with mode 0600 and never raises."""

    def _open(self):  # type: ignore[override]
        # Pre-create with 0600 so there is no world-readable race window.
        try:
            flags = os.O_CREAT | os.O_WRONLY
            flags |= os.O_APPEND if "a" in self.mode else os.O_TRUNC
            fd = os.open(self.baseFilename, flags, 0o600)
            os.close(fd)
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream

    def emit(self, record: logging.LogRecord) -> None:  # type: ignore[override]
        def _write() -> None:
            if self.shouldRollover(record):
                self.doRollover()
            msg = self.format(record)
            self.stream.write(msg + self.terminator)
            self.flush()

        _emit_file_safely(self, _write)


def _warn_runtime_once() -> None:
    global _runtime_warning_emitted
    with _state_lock:
        if _runtime_warning_emitted:
            return
        _runtime_warning_emitted = True
    try:
        sys.stderr.write(
            "openskydive: warning: file logging write failed; further write "
            "errors will be ignored\n"
        )
        sys.stderr.flush()
    except Exception:
        pass


def _emit_file_safely(handler: logging.Handler, write_call) -> None:
    try:
        if getattr(handler, "_openskydive_write_failed", False):
            return
        write_call()
    except Exception:
        try:
            handler._openskydive_write_failed = True  # type: ignore[attr-defined]
        except Exception:
            pass
        _warn_runtime_once()


class _TextFormatter(logging.Formatter):
    """UTC timestamp, level, component, concise single-line message."""

    converter = lambda *args: _dt.datetime.now(_dt.timezone.utc).timetuple()  # type: ignore[assignment]

    def __init__(self, *, include_timestamp: bool = True) -> None:
        if include_timestamp:
            fmt = "%(asctime)s %(levelname)s %(component)s %(message)s"
            datefmt = "%Y-%m-%dT%H:%M:%S"
        else:
            fmt = "%(levelname)s %(component)s: %(message)s"
            datefmt = None
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._include_timestamp = include_timestamp

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # type: ignore[override]
        dt = _dt.datetime.fromtimestamp(record.created, tz=_dt.timezone.utc)
        if self._include_timestamp:
            return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        return ""

    def format(self, record: logging.LogRecord) -> str:  # type: ignore[override]
        try:
            rec = copy.copy(record)
            if not hasattr(rec, "component") or not getattr(rec, "component"):
                setattr(rec, "component", _component_from_logger_name(rec.name))
            setattr(rec, "component", redact(str(getattr(rec, "component"))))
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            message = redact(message).replace("\r", "\\r").replace("\n", "\\n")
            rec.msg = message
            rec.args = ()
            if getattr(rec, "exc_text", None):
                rec.exc_text = redact(str(rec.exc_text))
            if rec.exc_info and not rec.exc_text:
                try:
                    rec.exc_text = redact(self.formatException(rec.exc_info))
                except Exception:
                    rec.exc_text = "<unformattable traceback>"
                rec.exc_info = None
            return super().format(rec)
        except Exception:
            try:
                return f"{record.levelname} {getattr(record, 'component', 'openskydive')}: <log formatting error>"
            except Exception:
                return "<log error>"


class _StderrHandler(logging.StreamHandler):
    """Console handler that resolves ``sys.stderr`` at write time.

    Rebinding dynamically keeps warnings visible under
    ``contextlib.redirect_stderr`` and CLI test capture even when logging was
    configured before stderr redirection.
    """

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:  # type: ignore[override]
        # StreamHandler.__init__ assigns self.stream; ignore and stay dynamic.
        pass


class _JsonlHandler(_SecureRotatingFileHandler):
    """Writes one compact JSON envelope per record and flushes each line."""

    def emit(self, record: logging.LogRecord) -> None:  # type: ignore[override]
        _emit_file_safely(self, lambda: self._emit_json(record))

    def _emit_json(self, record: logging.LogRecord) -> None:
        envelope = getattr(record, "osk_event", None)
        if not isinstance(envelope, dict):
            envelope = _envelope_from_log_record(record)
        try:
            line = json.dumps(
                envelope,
                ensure_ascii=False,
                separators=(",", ":"),
                default=_json_default,
                allow_nan=False,
            )
        except Exception:
            fallback = _minimal_envelope(
                level=record.levelname,
                type_="logging",
                event="serialize_error",
                component=_component_from_logger_name(record.name),
                data={"message": "<record could not be serialized>"},
            )
            line = json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))
        encoded_size = len((line + "\n").encode(self.encoding or "utf-8"))
        if (
            self.maxBytes
            and self.maxBytes > 0
            and self.stream.tell() > 0
            and self.stream.tell() + encoded_size >= self.maxBytes
        ):
            self.doRollover()
        self.stream.write(line + "\n")
        self.flush()


def _json_default(obj: Any) -> Any:
    return sanitize_payload(obj)


def _component_from_logger_name(name: str) -> str:
    if name.startswith(_logger_name + "."):
        return name[len(_logger_name) + 1 :]
    if name == _logger_name:
        return "app"
    return name or "app"


def _utc_timestamp() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _mono_ms() -> float:
    return round(time.monotonic() * 1000.0, 3)


def _current_context() -> dict[str, Any]:
    try:
        return dict(_context_var.get())
    except Exception:
        return {}


def snapshot_context() -> dict[str, Any]:
    """Return a plain-dict copy of the current correlation context.

    Use this before handing work to a raw thread and pass the result to
    ``log_context(**snapshot)`` inside that thread.  asyncio tasks inherit the
    context automatically.
    """

    return _current_context()


class _LogContextManager:
    def __init__(self, ids: dict[str, Any]) -> None:
        self._ids = ids
        self._token: contextvars.Token | None = None

    def __enter__(self) -> dict[str, Any]:
        current = _current_context()
        current.update(self._ids)
        self._token = _context_var.set(current)
        return current

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._token is not None:
            try:
                _context_var.reset(self._token)
            except Exception:
                pass
            self._token = None


def log_context(**ids: Any) -> _LogContextManager:
    """Context manager attaching correlation IDs to records in its scope.

    Recognized standard IDs are ``session_id``, ``run_id``, ``turn_id``,
    ``instruction_id``, ``call_id`` and ``step``; arbitrary additional IDs are
    stored too.  Pass ``None`` as a value to clear a key for the scope.  Nested
    managers restore the previous context on exit.
    """

    return _LogContextManager(dict(ids))


def new_call_id() -> str:
    """Return a fresh unique call identifier."""

    return "call-" + uuid.uuid4().hex[:16]


def _sanitize_id_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        return value
    if isinstance(value, str):
        return redact(value)
    return redact(_safe_repr(value))


def _build_envelope(
    *,
    level: str,
    type_: Any,
    event: Any,
    component: Any,
    data: Any,
    ids: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ctx = _current_context()
    record: dict[str, Any] = {
        "ts": _utc_timestamp(),
        "mono_ms": _mono_ms(),
        "seq": _next_seq(),
        "level": str(level),
        "type": redact(str(type_)),
        "event": redact(str(event)),
        "component": redact(str(component)),
        "pid": os.getpid(),
        "thread": threading.get_ident(),
    }
    # Standard context keys are always present (null when unset) for a stable
    # JSONL schema.
    for key in _STANDARD_CONTEXT_KEYS:
        record[key] = None
    for key, value in ctx.items():
        key_str = str(key)
        if key_str in {"ts", "mono_ms", "seq", "level", "type", "event", "component", "pid", "thread", "data"}:
            continue
        record[key_str] = _sanitize_id_value(value)
    if ids:
        for key, value in ids.items():
            key_str = str(key)
            if key_str in {"ts", "mono_ms", "seq", "level", "type", "event", "pid", "thread", "data"}:
                continue
            record[key_str] = _sanitize_id_value(value)
    if not isinstance(data, dict):
        data = {} if data is None else {"value": data}
    record["data"] = data
    return record


def _minimal_envelope(
    *,
    level: str,
    type_: Any,
    event: Any,
    component: Any,
    data: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "ts": _utc_timestamp(),
        "mono_ms": 0.0,
        "seq": _next_seq(),
        "level": str(level),
        "type": str(type_),
        "event": str(event),
        "component": str(component),
        "pid": os.getpid(),
        "thread": threading.get_ident(),
    }
    for key in _STANDARD_CONTEXT_KEYS:
        record[key] = None
    record["data"] = data if isinstance(data, dict) else {}
    return record


def _envelope_from_log_record(record: logging.LogRecord) -> dict[str, Any]:
    try:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        message = redact(message)
        data: dict[str, Any] = {"message": message}
        if record.exc_info:
            try:
                data["traceback"] = redact(
                    "".join(traceback.format_exception(*record.exc_info))
                )
            except Exception:
                data["traceback"] = "<unformattable traceback>"
        elif record.exc_text:
            data["traceback"] = redact(str(record.exc_text))
        if record.module:
            data.setdefault("module", str(record.module))
        if record.lineno:
            data.setdefault("lineno", int(record.lineno))
        if record.funcName:
            data.setdefault("func", str(record.funcName))
        return _build_envelope(
            level=record.levelname,
            type_="log",
            event="message",
            component=getattr(record, "component", None)
            or _component_from_logger_name(record.name),
            data=sanitize_payload(data),
        )
    except Exception:
        return _minimal_envelope(
            level=getattr(record, "levelname", "ERROR"),
            type_="logging",
            event="record_error",
            component="logging",
            data={"message": "<record could not be sanitized>"},
        )


def _name_handler(handler: logging.Handler, name: str, level: int | str = logging.NOTSET) -> logging.Handler:
    handler.set_name(name)
    handler.setLevel(level)
    return handler


def _resolve_level(level: Any) -> int:
    if isinstance(level, str):
        mapped = logging.getLevelName(level.upper())
        if isinstance(mapped, int):
            return mapped
        return logging.DEBUG
    try:
        return int(level)
    except Exception:
        return logging.DEBUG


def _bodies_from_config(log_bodies: bool | None, argv: Any) -> bool:
    if log_bodies is not None:
        return bool(log_bodies)
    args = sys.argv[1:] if argv is None else list(argv)
    if "--no-log-bodies" in args:
        return False
    env_value = os.environ.get("OPENSKYDIVE_LOG_BODIES")
    if env_value is not None:
        if env_value.strip().lower() in {"0", "false", "no", "off", "disable", "disabled"}:
            return False
    return True


# ---------------------------------------------------------------------------
# Public configuration / lifecycle API


def configure_logging(
    *,
    log_dir: os.PathLike[str] | str | None = None,
    level: Any = "DEBUG",
    log_bodies: bool | None = None,
    argv: list[str] | tuple[str, ...] | None = None,
    console_level: Any = "WARNING",
    max_bytes: int | None = None,
    backups: int | None = None,
) -> LoggingState:
    """Configure process-wide OpenSkydive logging.

    Parameters
    ----------
    log_dir:
        Directory for log files.  Defaults to ``OPENSKYDIVE_LOG_DIR``, then
        ``$XDG_STATE_HOME/openskydive/logs``, then
        ``~/.local/state/openskydive/logs``.  Created with mode 0700.
    level:
        File log level (default ``"DEBUG"``).
    log_bodies:
        Whether full prompt/response/decision bodies are stored in JSONL.  If
        ``None``, ``--no-log-bodies`` in *argv* (or ``sys.argv[1:]`` when
        *argv* is None) or the env var ``OPENSKYDIVE_LOG_BODIES=0`` disables
        them; development default is ``True``.
    argv:
        Command-line arguments to inspect for ``--no-log-bodies``.
    console_level:
        Minimum level mirrored to stderr (default ``"WARNING"``, keeping CLI
        output clean).
    max_bytes:
        Rotating file size limit.  When ``None``, ``openskydive.log`` uses
        16 MiB and ``events.jsonl`` uses 64 MiB.  When supplied explicitly it
        applies to both files (handy for tests/dev rotation).
    backups:
        Number of rotated backups to keep (default 5).

    Repeating the identical call is idempotent: existing handlers and state are
    returned unchanged without duplicate records.  Calling with a different
    configuration closes and replaces the previous handlers.  If the log
    directory cannot be written, a single stderr warning is emitted, file
    logging is marked disabled, and this call still returns normally.
    """

    global _state, _configured_signature, _handlers, _runtime_warning_emitted

    resolved_dir = Path(log_dir).expanduser() if log_dir is not None else default_log_dir()
    effective_level = _resolve_level(level)
    effective_console = _resolve_level(console_level)
    effective_bodies = _bodies_from_config(log_bodies, argv)
    text_max = DEFAULT_TEXT_MAX_BYTES if max_bytes is None else max(0, int(max_bytes))
    jsonl_max = DEFAULT_JSONL_MAX_BYTES if max_bytes is None else max(0, int(max_bytes))
    backup_count = DEFAULT_BACKUPS if backups is None else max(0, int(backups))
    text_path = resolved_dir / "openskydive.log"
    jsonl_path = resolved_dir / "events.jsonl"

    signature = (
        os.path.abspath(os.fspath(resolved_dir)),
        effective_level,
        effective_bodies,
        effective_console,
        text_max,
        jsonl_max,
        backup_count,
    )

    with _state_lock:
        if (
            _configured_signature == signature
            and _state is not None
            and (_handlers or not _state.enabled)
        ):
            # Same active configuration (or same known-unwritable config).
            _state.bodies = effective_bodies
            return _state

        # Close and remove any handlers from a previous configuration.  All
        # handlers on the OpenSkydive logger are owned by this module.
        parent = logging.getLogger(_logger_name)
        _detach_handlers_locked(parent)

        parent.setLevel(effective_level)
        parent.propagate = False
        _runtime_warning_emitted = False

        console_handler = _StderrHandler()
        _name_handler(console_handler, "openskydive-console", effective_console)
        console_handler.setFormatter(_TextFormatter(include_timestamp=False))

        created_handlers: list[logging.Handler] = []
        enabled = True
        failure: BaseException | None = None
        text_handler: logging.Handler | None = None
        json_handler: logging.Handler | None = None
        try:
            _ensure_private_dir(resolved_dir)
            text_handler = _SecureRotatingFileHandler(
                str(text_path),
                maxBytes=text_max,
                backupCount=backup_count,
                encoding="utf-8",
                delay=False,
            )
            created_handlers.append(text_handler)
            _name_handler(text_handler, "openskydive-text", logging.NOTSET)
            text_handler.setFormatter(_TextFormatter(include_timestamp=True))
            try:
                os.chmod(text_path, 0o600)
            except OSError:
                pass

            json_handler = _JsonlHandler(
                str(jsonl_path),
                maxBytes=jsonl_max,
                backupCount=backup_count,
                encoding="utf-8",
                delay=False,
            )
            created_handlers.append(json_handler)
            _name_handler(json_handler, "openskydive-jsonl", logging.NOTSET)
            json_handler.setFormatter(logging.Formatter("%(message)s"))
            try:
                os.chmod(jsonl_path, 0o600)
            except OSError:
                pass
        except Exception as exc:
            failure = exc
            enabled = False
            for handler in created_handlers:
                try:
                    handler.close()
                except Exception:
                    pass
            created_handlers = []

        if failure is not None:
            try:
                sys.stderr.write(
                    "openskydive: warning: file logging disabled (%s)\n"
                    % redact(f"{type(failure).__name__}: {failure}")
                )
                sys.stderr.flush()
            except Exception:
                pass

        parent.addHandler(console_handler)
        for handler in created_handlers:
            parent.addHandler(handler)
        _handlers = [console_handler, *created_handlers]

        _state = LoggingState(
            log_dir=resolved_dir,
            text_path=text_path,
            jsonl_path=jsonl_path,
            enabled=enabled,
            bodies=effective_bodies,
            level=effective_level,
            console_level=effective_console,
        )
        _configured_signature = signature
        _register_atexit_once()
        return _state


def _detach_handlers_locked(parent: logging.Logger) -> None:
    for handler in list(parent.handlers):
        try:
            parent.removeHandler(handler)
        except Exception:
            pass
        try:
            handler.flush()
        except Exception:
            pass
        try:
            handler.close()
        except Exception:
            pass
    try:
        parent.handlers = []
    except Exception:
        pass


def _register_atexit_once() -> None:
    global _shutdown_registered
    if _shutdown_registered:
        return
    _shutdown_registered = True
    try:
        atexit.register(shutdown_logging)
    except Exception:
        pass


def get_logging_state() -> LoggingState | None:
    """Return the current :class:`LoggingState` or ``None`` if unconfigured."""

    with _state_lock:
        return _state


def bodies_enabled() -> bool:
    """Return whether full request/response bodies are currently recorded."""

    with _state_lock:
        if _state is not None:
            return bool(_state.bodies)
        # Before configure, infer the development default without creating files.
        return _bodies_from_config(None, None)


def set_bodies_enabled(enabled: bool) -> bool:
    """Enable or disable full body capture at runtime; return the new value."""

    with _state_lock:
        if _state is not None:
            _state.bodies = bool(enabled)
        # Ensure configure_logging's signature reflects the runtime change only
        # via state comparison; an explicit future configure still applies.
        return bool(enabled)


def shutdown_logging() -> None:
    """Flush and close logging handlers; safe to call repeatedly.

    Registered with :mod:`atexit` after the first successful configuration.
    A later :func:`configure_logging` call re-opens handlers normally.
    """

    global _configured_signature, _state
    with _state_lock:
        parent = logging.getLogger(_logger_name)
        _detach_handlers_locked(parent)
        _handlers.clear()
        _configured_signature = None
        _state = None


# ---------------------------------------------------------------------------
# Logger and event helpers


def get_logger(component: str) -> logging.Logger:
    """Return ``logging.getLogger("openskydive." + component)``.

    Does not configure handlers or create files; call
    :func:`configure_logging` once at application startup.
    """

    return logging.getLogger(f"{_logger_name}.{component}")


def _compact_value(value: Any, max_len: int = 80) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = value.replace("\r", "\\r").replace("\n", "\\n")
    elif isinstance(value, Mapping):
        text = f"{{{len(value)} keys}}"
    elif isinstance(value, (list, tuple, set)):
        text = f"[{len(value)} items]"
    else:
        text = _safe_repr(value)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def _compact_fields(
    fields: Mapping[str, Any],
    *,
    skip: set[str] | None = None,
    max_fields: int = 10,
) -> str:
    skip = skip or set()
    parts: list[str] = []
    for key, value in fields.items():
        if key in skip or value is None:
            continue
        parts.append(f"{key}={_compact_value(value)}")
        if len(parts) >= max_fields:
            break
    return (" " + " ".join(parts)) if parts else ""


_HUMAN_BODY_KEYS = {
    "request",
    "response",
    "questions",
    "state",
    "answers",
    "traceback",
    "messages",
    "extra",
    "request_meta",
    "response_meta",
}


def _coerce_event_level(level: Any) -> tuple[int, str]:
    if isinstance(level, str):
        numeric = _resolve_level(level)
        name = logging.getLevelName(numeric)
        if not isinstance(name, str):
            name = str(level).upper()
        return numeric, name
    try:
        numeric = int(level)
    except Exception:
        numeric = logging.INFO
    name = logging.getLevelName(numeric)
    if not isinstance(name, str):
        name = "INFO"
    return numeric, name


def log_event(
    type: str,
    event: str,
    data: Mapping[str, Any] | Any = None,
    *,
    level: Any = logging.INFO,
    **ids: Any,
) -> None:
    """Write one structured JSONL record and one concise human-readable line.

    ``type`` is the event category (``lifecycle``, ``config``, ``session``,
    ``plan``, ``guard``, ``action``, ``verify``, ``model_call``, ``decision``,
    ``stt``, ``http``, ``ui``, ``error``, ``capture``, ...).  ``event`` names
    what happened.  ``data`` is sanitized recursively and stored under the
    envelope's ``data`` key; correlation IDs from the current
    :func:`log_context` are included automatically and explicit ``ids``
    override them for this record.  A ``component`` keyword, if supplied,
    labels the record/line; otherwise *type* is used.

    Never raises and never duplicates the event: exactly one text line and
    one JSONL line are emitted per call.
    """

    try:
        numeric, level_name = _coerce_event_level(level)
        with _log_lock:
            id_values = dict(ids)
            component = id_values.pop("component", None)
            if not component:
                component = _current_context().get("component") or type
            sanitized_data = sanitize_payload(data)
            if not isinstance(sanitized_data, dict):
                sanitized_data = {} if data is None else {"value": sanitized_data}
            envelope = _build_envelope(
                level=level_name,
                type_=type,
                event=event,
                component=component,
                data=sanitized_data,
                ids=id_values,
            )
            human = (
                redact(str(event))
                + _compact_fields(
                    sanitized_data,
                    skip=_HUMAN_BODY_KEYS,
                )
            )
            _emit_api_record(
                logger=get_logger("event"),
                numeric=numeric,
                component=str(component),
                human_message=human,
                envelope=envelope,
            )
    except Exception:
        pass


def _emit_api_record(
    *,
    logger: logging.Logger,
    numeric: int,
    component: str,
    human_message: str,
    envelope: dict[str, Any],
) -> None:
    try:
        if not logger.isEnabledFor(numeric):
            return
        component = redact(str(component))
        record = logger.makeRecord(
            logger.name,
            numeric,
            __file__,
            0,
            human_message,
            (),
            None,
        )
        record.component = component
        record.osk_event = envelope
        # Preserve one fixed component on every handler regardless of which
        # child logger was used to emit.
        logger.handle(record)
    except Exception:
        pass


def _json_chars_estimate(value: Any, depth: int = 0) -> int:
    """Cheap JSON-length estimate without serializing large string bodies."""
    if depth > 12:
        return 0
    if value is None:
        return 4
    if isinstance(value, bool):
        return 5 if value else 4
    if isinstance(value, (int, float)):
        return len(str(value))
    if isinstance(value, str):
        # Quotes plus escaped control/quote chars; base64/image URLs are
        # effectively unescaped and dominate the payload size.
        return len(value) + 2
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value) + 2
    if isinstance(value, Mapping):
        total = 2
        for k, v in value.items():
            total += _json_chars_estimate(str(k), depth + 1) + 1
            total += _json_chars_estimate(v, depth + 1) + 1
        return total
    if isinstance(value, (list, tuple)):
        total = 2
        for item in value:
            total += _json_chars_estimate(item, depth + 1) + 1
        return total
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return len(_safe_repr(value))


def _summarize_body(body: Any) -> dict[str, Any]:
    """Return content-free structural metadata for a request/response body."""

    meta: dict[str, Any] = {}
    try:
        if body is None:
            meta["present"] = False
            meta["type"] = "none"
            return meta
        meta["present"] = True
        meta["type"] = type(body).__name__
        if isinstance(body, str):
            meta["chars"] = len(body)
            meta["lines"] = body.count("\n") + (1 if body else 0)
            return meta
        if isinstance(body, (bytes, bytearray, memoryview)):
            meta["bytes"] = len(bytes(body))
            return meta
        if isinstance(body, Mapping):
            meta["keys"] = [str(k) for k in list(body.keys())[:50]]
            messages = body.get("messages")
            if messages is None:
                messages = body.get("input")
            if isinstance(messages, (list, tuple)):
                meta["message_count"] = len(messages)
                roles: list[Any] = []
                lengths: list[int] = []
                for message in messages[:100]:
                    if isinstance(message, Mapping):
                        roles.append(message.get("role", "?"))
                        content = message.get("content")
                        if isinstance(content, str):
                            lengths.append(len(content))
                        elif content is None:
                            lengths.append(0)
                        else:
                            lengths.append(_json_chars_estimate(content))
                    elif isinstance(message, str):
                        roles.append("?")
                        lengths.append(len(message))
                    else:
                        roles.append("?")
                        lengths.append(0)
                meta["roles"] = roles
                meta["message_chars"] = lengths
            prompt = body.get("prompt")
            if isinstance(prompt, str):
                meta["prompt_chars"] = len(prompt)
            system_prompt = body.get("system")
            if isinstance(system_prompt, str):
                meta["system_chars"] = len(system_prompt)
            meta["serialized_chars"] = _json_chars_estimate(body)
            return meta
        if isinstance(body, (list, tuple)):
            meta["count"] = len(body)
            if body and all(isinstance(item, Mapping) for item in body[:100]):
                meta["roles"] = [item.get("role", "?") for item in body[:100]]
            return meta
        try:
            meta["serialized_chars"] = len(
                json.dumps(body, ensure_ascii=False, default=str)
            )
        except Exception:
            meta["serialized_chars"] = len(_safe_repr(body))
    except Exception:
        meta.setdefault("type", type(body).__name__)
    return meta


def _format_error(error: Any) -> str:
    if error is None:
        return ""
    if isinstance(error, BaseException):
        text = f"{type(error).__name__}: {error}"
    else:
        text = str(error)
    try:
        return redact(text)
    except Exception:
        return MARK


def _status_level(status: Any, error: Any) -> tuple[int, str]:
    if error is not None:
        return logging.ERROR, "ERROR"
    text = str(status or "ok").strip().lower()
    if text in {"error", "failed", "fail", "exception", "timeout", "denied", "rejected"}:
        return logging.ERROR, "ERROR"
    if text in {"warn", "warning", "retry", "degraded"}:
        return logging.WARNING, "WARNING"
    return logging.INFO, "INFO"


def log_model_call(
    component: str,
    *,
    model: Any = None,
    backend: Any = None,
    endpoint: Any = None,
    request: Any = None,
    response: Any = None,
    duration_ms: Any = 0.0,
    status: Any = "ok",
    error: Any = None,
    extra: Any = None,
    call_id: str | None = None,
    **ids: Any,
) -> None:
    """Record exactly one LLM/model call with redacted request/response bodies.

    When bodies are enabled (development default) the full sanitized
    ``request`` and ``response`` are stored in the JSONL record.  When bodies
    are disabled those keys are omitted; content-free ``request_meta`` and
    ``response_meta`` summaries (roles, message counts, character lengths,
    structured keys) remain along with model/backend/endpoint, duration,
    status, error and optional ``extra`` metadata.  Sensitive headers/keys,
    binary media and remembered/env secrets are always scrubbed.

    ``call_id`` defaults to the active context's call ID and otherwise a new
    unique ID from :func:`new_call_id`.  Calls with error statuses are logged
    at ERROR (or WARNING for degraded states) so the console sees them.
    """

    try:
        with _log_lock:
            context = _current_context()
            resolved_call_id = (
                call_id
                or context.get("call_id")
                or new_call_id()
            )
            id_values = dict(ids)
            id_values["call_id"] = resolved_call_id
            # Avoid duplicate/conflicting component keyword in IDs.
            id_values.pop("component", None)

            sanitized_extra = sanitize_payload(extra) if extra is not None else None
            data: dict[str, Any] = {
                "model": sanitize_payload(model),
                "backend": sanitize_payload(backend),
                "endpoint": sanitize_payload(endpoint),
                "duration_ms": sanitize_payload(duration_ms),
                "status": sanitize_payload(status),
                "request_meta": _summarize_body(request),
                "response_meta": _summarize_body(response),
            }
            if error is not None:
                data["error"] = _format_error(error)
            if isinstance(response, Mapping) and "usage" in response:
                data["usage"] = sanitize_payload(response.get("usage"))
            if sanitized_extra is not None:
                data["extra"] = sanitized_extra

            if bodies_enabled():
                data["request"] = sanitize_payload(request)
                data["response"] = sanitize_payload(response)

            numeric, level_name = _status_level(status, error)
            envelope = _build_envelope(
                level=level_name,
                type_="model_call",
                event="model_call",
                component=component,
                data=data,
                ids=id_values,
            )
            human_fields = {
                "call_id": resolved_call_id,
                "model": model,
                "backend": backend,
                "status": status,
                "duration_ms": duration_ms,
            }
            if error is not None:
                human_fields["error"] = _format_error(error)
            human = "model_call" + _compact_fields(human_fields, max_fields=6)
            _emit_api_record(
                logger=get_logger(str(component)),
                numeric=numeric,
                component=str(component),
                human_message=human,
                envelope=envelope,
            )
    except Exception:
        pass


def log_decision(
    component: str,
    *,
    questions: Any = None,
    state: Any = None,
    answers: Any = None,
    probability: Any = None,
    reason: Any = None,
    duration_ms: Any = None,
    backend: Any = None,
    model: Any = None,
    status: Any = "ok",
    error: Any = None,
    extra: Any = None,
    **ids: Any,
) -> None:
    """Record a decision made by the decider, verifier, STT or generic logic.

    ``probability``, ``reason``, ``duration_ms``, ``backend``, ``model``,
    ``status`` and ``error`` are compact metadata and always included
    (redacted).  Potentially large inputs/outputs ``questions``, ``state`` and
    ``answers`` follow the body-capture policy: stored sanitized when bodies
    are enabled, otherwise replaced by ``*_meta`` structural summaries.
    """

    try:
        with _log_lock:
            id_values = dict(ids)
            id_values.pop("component", None)
            sanitized_extra = sanitize_payload(extra) if extra is not None else None
            data: dict[str, Any] = {
                "probability": sanitize_payload(probability),
                "reason": sanitize_payload(reason),
                "duration_ms": sanitize_payload(duration_ms),
                "backend": sanitize_payload(backend),
                "model": sanitize_payload(model),
                "status": sanitize_payload(status),
            }
            if error is not None:
                data["error"] = _format_error(error)
            if sanitized_extra is not None:
                data["extra"] = sanitized_extra
            if bodies_enabled():
                data["questions"] = sanitize_payload(questions)
                data["state"] = sanitize_payload(state)
                data["answers"] = sanitize_payload(answers)
            else:
                data["questions_meta"] = _summarize_body(questions)
                data["state_meta"] = _summarize_body(state)
                data["answers_meta"] = _summarize_body(answers)

            numeric, level_name = _status_level(status, error)
            envelope = _build_envelope(
                level=level_name,
                type_="decision",
                event="decision",
                component=component,
                data=data,
                ids=id_values,
            )
            human_fields = {
                "status": status,
                "probability": probability,
                "duration_ms": duration_ms,
                "backend": backend,
                "model": model,
                "reason": reason,
            }
            if error is not None:
                human_fields["error"] = _format_error(error)
            human = "decision" + _compact_fields(human_fields, max_fields=6)
            _emit_api_record(
                logger=get_logger(str(component)),
                numeric=numeric,
                component=str(component),
                human_message=human,
                envelope=envelope,
            )
    except Exception:
        pass


def log_exception(
    component: str,
    exc: BaseException,
    *,
    event: str | None = None,
    **fields: Any,
) -> None:
    """Log an exception with a redacted message and full redacted traceback.

    Recognized correlation ID keyword fields (``session_id``, ``call_id``,
    etc.) are lifted to the envelope and left out of ``data``; all remaining
    fields are sanitized into ``data``.  ``event`` defaults to the exception
    class name.
    """

    try:
        exc_type = type(exc)
        exc_name = exc_type.__name__
        # Build message defensively: custom __str__ could raise or leak args.
        try:
            raw_message = str(exc)
        except Exception:
            raw_message = _safe_repr(exc)
        message = _replace_known_secrets(f"{exc_name}: {raw_message}", ())
        try:
            tb_text = "".join(
                traceback.format_exception(exc_type, exc, exc.__traceback__)
            )
        except Exception:
            tb_text = f"{exc_name}: {raw_message}"
        tb_text = redact(tb_text)

        id_values: dict[str, Any] = {}
        data_fields: dict[str, Any] = {}
        for key, value in fields.items():
            if key in _STANDARD_CONTEXT_KEYS:
                id_values[key] = value
            else:
                data_fields[key] = value
        # Extra keyword fields are flattened into data alongside the exception
        # details for convenient structured queries.
        sanitized_fields = sanitize_payload(data_fields) if data_fields else {}
        data: dict[str, Any] = (
            sanitized_fields if isinstance(sanitized_fields, dict) else {"fields": sanitized_fields}
        )
        data.update(
            {
                "exception_type": exc_name,
                "message": redact(message),
                "traceback": tb_text,
            }
        )
        data = sanitize_payload(data)
        event_name = event or exc_name
        envelope = _build_envelope(
            level="ERROR",
            type_="error",
            event=event_name,
            component=component,
            data=data,
            ids=id_values,
        )
        short_message = redact(message)
        if len(short_message) > 160:
            short_message = short_message[:157] + "..."
        human = (
            f"{redact(str(event_name))}: {short_message}"
            + _compact_fields(
                {k: v for k, v in fields.items() if k not in _STANDARD_CONTEXT_KEYS},
                skip=_HUMAN_BODY_KEYS,
                max_fields=4,
            )
        )
        _emit_api_record(
            logger=get_logger(str(component)),
            numeric=logging.ERROR,
            component=str(component),
            human_message=human,
            envelope=envelope,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Uncaught exception hooks


_hooks_guard = threading.local()
_install_lock = threading.RLock()


def install_exception_hooks() -> None:
    """Chain ``sys.excepthook`` and ``threading.excepthook`` to log uncaught errors.

    Previous hooks are preserved and still called.  Installation is idempotent
    (already-wrapped hooks are not wrapped again) and re-entrancy safe: a
    failure inside our logging path is swallowed and guarded against loops, so
    it can never replace or crash the original exception handling.
    """

    with _install_lock:
        prev_sys = sys.excepthook
        if not getattr(prev_sys, "_openskydive_hook", False):
            def _sys_hook(exc_type, exc_value, exc_tb) -> None:  # type: ignore[no-untyped-def]
                if getattr(_hooks_guard, "active", False):
                    return
                _hooks_guard.active = True
                try:
                    try:
                        exc_obj = exc_value if isinstance(exc_value, BaseException) else None
                        if exc_obj is None:
                            try:
                                exc_obj = exc_type(exc_value)  # type: ignore[call-arg]
                            except Exception:
                                exc_obj = RuntimeError(f"{exc_type}: {exc_value}")
                        log_exception(
                            "excepthook",
                            exc_obj,
                            event="uncaught_exception",
                        )
                    except Exception:
                        pass
                    try:
                        prev_sys(exc_type, exc_value, exc_tb)
                    except Exception:
                        try:
                            sys.__excepthook__(exc_type, exc_value, exc_tb)
                        except Exception:
                            pass
                finally:
                    _hooks_guard.active = False

            _sys_hook._openskydive_hook = True  # type: ignore[attr-defined]
            sys.excepthook = _sys_hook

        prev_threading = threading.excepthook
        if not getattr(prev_threading, "_openskydive_hook", False):
            def _thread_hook(args) -> None:  # type: ignore[no-untyped-def]
                if getattr(_hooks_guard, "active", False):
                    try:
                        prev_threading(args)
                    except Exception:
                        pass
                    return
                _hooks_guard.active = True
                try:
                    try:
                        exc_value = getattr(args, "exc_value", None)
                        if isinstance(exc_value, BaseException):
                            log_exception(
                                "thread",
                                exc_value,
                                event="uncaught_thread_exception",
                            )
                    except Exception:
                        pass
                    try:
                        prev_threading(args)
                    except Exception:
                        try:
                            thread = getattr(args, "thread", None)
                            if thread is not None:
                                print(
                                    f"Exception in thread {thread.name}:",
                                    file=sys.stderr,
                                )
                            traceback.print_exception(
                                getattr(args, "exc_type", None),
                                getattr(args, "exc_value", None),
                                getattr(args, "exc_traceback", None),
                                file=sys.stderr,
                            )
                        except Exception:
                            pass
                finally:
                    _hooks_guard.active = False

            _thread_hook._openskydive_hook = True  # type: ignore[attr-defined]
            threading.excepthook = _thread_hook
