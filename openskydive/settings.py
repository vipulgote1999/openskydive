"""Local OpenSkydive settings store (provider/backend, keys, models, voice).

Settings are persisted as a private JSON file (mode 0600, atomic replace)
at ``$OPENSKYDIVE_CONFIG`` or ``~/.config/openskydive/config.json``.
Secrets (the provider API key) are write-only through the web API: safe
views expose only ``hasApiKey`` / a fixed mask, never the raw key.  No
network probes happen on load/save; explicit test/fetch helpers are
separate and redact every error.

Startup merge precedence (implemented by :func:`effective_settings`):
CLI explicit flags > environment > saved config > built-in defaults.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import logging_utils as _logging_utils
from .opencode_auth import load_opencode_go_key
from .providers import ProviderError, resolve_provider
from .redact import redact
from .verify import EscalatingVerifier, OpenAICompatibleVerifier, resolve_verifier

# ---------------------------------------------------------------------------
# Presets / defaults (OpenCode Go + DeepSeek V4.1 Flash 1214)

OPENCODE_GO_PRESET = "opencode-go"
OPENCODE_GO_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_MODEL_LABEL = "DeepSeek V4.1 Flash 1214"
DEFAULT_MODEL_CANONICAL = "deepseek/deepseek-v4.1-flash-1214"

# Static fallback catalog from the OpenCode Go /models survey.  IDs are API
# model IDs (the canonical metadata id is display-only, never sent to chat).
OPENCODE_GO_FALLBACK_MODELS: list[str] = [
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-fast",
    "deepseek-v4-pro",
    "glm-5.3",
    "glm-5.3-flash",
    "glm-5.4",
    "gpt-6-luna",
    "mimo-v2.6-flash",
    "mimo-v2.6-pro",
    "minimax-m3",
    "minimax-m3.1-flash",
    "minimax-m4",
    "gemini-4-argon",
    "hy4",
    "hy4-flash",
    "qwen4-max",
    "longcat-2.5",
    "step-5",
    "muse-ember-1.1",
    "subq-savant-1.4-free",
    "beam-contributor",
    "iceman-contributor-free",
    "jev-1.14",
    "gemini-decision-1",
    "gemini-decision-2",
    "gpt-6-luna-decision",
    "text-embedding-3-small",
    "qwen3-embedding-8b",
    "gemini-embedding-2",
]
_MODEL_METADATA: dict[str, dict[str, Any]] = {
    "deepseek-v4.1-flash": {
        "label": DEFAULT_MODEL_LABEL,
        "canonical": DEFAULT_MODEL_CANONICAL,
        "vision": True,
        "reasoning": True,
    },
    "deepseek-v4.1-flash-fast": {"label": "DeepSeek V4.1 Flash Fast", "vision": True},
    "deepseek-v4-pro": {
        "label": "DeepSeek V4 Pro",
        "vision": False,
        "note": "text-only — not recommended for screenshot planning",
    },
    "ll-alpha-free": {"label": "LL Alpha (free)"},
    "exo-free": {"label": "Exo (free)"},
    "big-pickle": {"label": "Big Pickle"},
    "mimo-v2.5-free": {"label": "MiMo v2.5 (free)"},
    "nemotron-3.5-super-vl-free": {"label": "Nemotron 3.5 Super VL (free)"},
    "nemotron-3.5-lightning-free": {"label": "Nemotron 3.5 Lightning (free)"},
    "nemotron-3-ultra-free": {"label": "Nemotron 3 Ultra (free)"},
    "jev-1.13": {"label": "JEV 1.13"},
    "jev-1.13-free": {"label": "JEV 1.13 (free)"},
    "jev-1.14": {"label": "JEV 1.14"},
    "claude-sonnet-5-5": {"label": "Claude Sonnet 5.5", "vision": True},
    "claude-haiku-5-5": {"label": "Claude Haiku 5.5", "vision": True},
    "gpt-6.1-sol": {"label": "GPT-6.1 Sol", "vision": True},
    "gpt-6-luna": {"label": "GPT-6 Luna", "vision": True},
    "glm-5.3": {"label": "GLM 5.3"},
    "glm-5.3-flash": {"label": "GLM 5.3 Flash"},
    "glm-5.4": {"label": "GLM 5.4"},
    "gemini-4-argon": {"label": "Gemini 4 Argon", "vision": True},
    "grok-4.7": {"label": "Grok 4.7"},
    "mistral-large-4": {"label": "Mistral Large 4"},
    "muse-wonder-1.0": {"label": "Muse Wonder 1.0"},
    "muse-spark-1.3": {"label": "Muse Spark 1.3"},
    "muse-ember-1.1": {"label": "Muse Ember 1.1"},
    "qwen4-max": {"label": "Qwen 4 Max"},
    "minimax-m3": {"label": "MiniMax M3"},
    "minimax-m3.1-flash": {"label": "MiniMax M3.1 Flash"},
    "minimax-m4": {"label": "MiniMax M4"},
    "mimo-v2.6-flash": {"label": "MiMo v2.6 Flash"},
    "mimo-v2.6-pro": {"label": "MiMo v2.6 Pro"},
    "hy4": {"label": "HY4"},
    "hy4-flash": {"label": "HY4 Flash"},
    "longcat-2.5": {"label": "LongCat 2.5"},
    "step-5": {"label": "Step 5"},
    "subq-savant-1.4-free": {"label": "SubQ Savant 1.4 (free)"},
    "beam-contributor": {"label": "Beam Contributor"},
    "iceman-contributor-free": {"label": "Iceman Contributor (free)"},
    "gemini-decision-1": {"label": "Gemini Decision 1"},
    "gemini-decision-2": {"label": "Gemini Decision 2"},
    "gpt-6-luna-decision": {"label": "GPT-6 Luna Decision"},
    "text-embedding-3-small": {"label": "Text Embedding 3 Small", "embedding": True},
    "qwen3-embedding-8b": {"label": "Qwen3 Embedding 8B", "embedding": True},
    "gemini-embedding-2": {"label": "Gemini Embedding 2", "embedding": True},
}

MAX_SETTINGS_BYTES = 256 * 1024
MAX_MODELS_BYTES = 2 * 1024 * 1024
MODELS_TIMEOUT_S = 6.0
_MODELS_SESSION_ID = uuid.uuid4().hex

PROVIDER_PRESETS = (OPENCODE_GO_PRESET, "openai-compatible", "dexter")
BACKENDS = (
    "auto", "planned", "hybrid", "dexter", "openai-compatible", "mock",
    "d1-omni", "fallback", "realtime-audio",
)
UI_BACKENDS = (
    "auto", "planned", "hybrid", "openai-compatible", "dexter", "mock",
)
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "max")
STT_BACKENDS = ("auto", "hex", "whisper")
VERIFIER_MODES = ("off", "heuristic", "local", "openai-compatible", "ollaya")
DECIDER_MODES = ("off", "local", "openai-compatible", "ollaya")

DEFAULT_SETTINGS: dict[str, Any] = {
    "backend": "auto",
    "provider_preset": OPENCODE_GO_PRESET,
    "base_url": OPENCODE_GO_BASE_URL,
    "api_key": "",
    "model": DEFAULT_MODEL,
    "reasoning_effort": "none",
    "stream": True,
    "dexter_url": "ws://127.0.0.1:8765/ws",
    "verifier": "off",
    "verifier_model": "",
    "decider": "off",
    "decider_model": "",
    "stt": "auto",
    "allow_mock": False,
}
SECRET_FIELDS = frozenset({"api_key"})
SAFE_FIELDS = tuple(k for k in DEFAULT_SETTINGS if k not in SECRET_FIELDS)


class SettingsError(ValueError):
    """Invalid settings update / settings operation (secret-free message)."""


# ---------------------------------------------------------------------------
# Development logging helpers (never log secrets, keys or raw .env values)


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _log_settings(event: str, data: dict[str, Any] | None = None, *,
                  level: int = logging.DEBUG) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "config", event, data or {}, level=level, component="settings")
    except Exception:
        pass


def _safe_log_endpoint(url: Any, *secrets: Any) -> str:
    """Return a log-safe endpoint string without credentials/query tokens."""
    try:
        text = str(url)
    except Exception:
        return "<unprintable>"
    try:
        text = _logging_utils.redact(text)
        scheme_sep = "://"
        if scheme_sep in text:
            scheme, rest = text.split(scheme_sep, 1)
            authority_end = len(rest)
            for sep in ("/", "?", "#"):
                pos = rest.find(sep)
                if pos >= 0:
                    authority_end = min(authority_end, pos)
            authority = rest[:authority_end]
            tail = rest[authority_end:]
            if "@" in authority:
                authority = _logging_utils.MARK + "@" + authority.rsplit("@", 1)[1]
            if "?" in tail:
                tail = tail.split("?", 1)[0] + "?[redacted]"
            if "#" in tail:
                tail = tail.split("#", 1)[0] + "#[redacted]"
            text = f"{scheme}{scheme_sep}{authority}{tail}"
        else:
            if "?" in text:
                text = text.split("?", 1)[0] + "?[redacted]"
            if "#" in text:
                text = text.split("#", 1)[0] + "#[redacted]"
        extras = tuple(
            secret for secret in secrets
            if isinstance(secret, str) and len(secret) >= 8
        )
        return _logging_utils.redact(text, extras)
    except Exception:
        try:
            return _logging_utils.redact(str(url))
        except Exception:
            return "[redacted]"


def _settings_log_fields(settings: dict[str, Any]) -> dict[str, Any]:
    """Safe, secret-free summary of settings for structured logs."""
    if not isinstance(settings, dict):
        return {}
    raw_key = settings.get("api_key")
    has_key = isinstance(raw_key, str) and bool(raw_key.strip())
    fields = {
        "backend": settings.get("backend"),
        "provider_preset": settings.get("provider_preset"),
        "base_url": _safe_log_endpoint(settings.get("base_url") or ""),
        "model": settings.get("model"),
        "reasoning_effort": settings.get("reasoning_effort"),
        "stream": bool(settings.get("stream", True)),
        "dexter_url": _safe_log_endpoint(settings.get("dexter_url") or ""),
        "verifier": settings.get("verifier"),
        "verifier_model": settings.get("verifier_model"),
        "decider": settings.get("decider"),
        "decider_model": settings.get("decider_model"),
        "stt": settings.get("stt"),
        "allow_mock": bool(settings.get("allow_mock", False)),
        "api_key_present": has_key,
        "api_key_masked": "••••••••" if has_key else "",
    }
    return fields


# ---------------------------------------------------------------------------
# Optional .env loading (explicit allowlist, never overrides non-empty env
# unless requested, skipped automatically under unittest/opt-out)

DOTENV_ALLOWED_KEYS = frozenset({
    "OPENCODE_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "OPENSKYDIVE_BACKEND",
    "OPENSKYDIVE_MODEL",
    "OPENSKYDIVE_REASONING_EFFORT",
    "OPENSKYDIVE_STREAM",
    "OPENSKYDIVE_DEXTER_WS_URL",
    "OPENSKYDIVE_VERIFIER",
    "OPENSKYDIVE_DECIDER",
    "OPENSKYDIVE_GUI_STT",
    "OPENSKYDIVE_ALLOW_MOCK",
    "OLLAYA_API_KEY",
    "OPENSKYDIVE_OLLAYA_MODEL",
    "OPENSKYDIVE_OLLAYA_URL",
    "OPENSKYDIVE_OLLAYA_TIMEOUT",
    "OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD",
})
_DOTENV_ENV_FILE = "OPENSKYDIVE_ENV_FILE"
_DOTENV_OPT_OUT = "OPENSKYDIVE_NO_DOTENV"
_DOTENV_AUTOLOAD_LOCK = threading.Lock()
_DOTENV_AUTOLOAD_DONE = False
_DOTENV_LAST_LOAD_LOGGED: tuple[str, ...] | None = None


def dotenv_search_paths() -> list[Path]:
    """Candidate default ``.env`` paths: cwd first, then the repo root."""
    paths: list[Path] = []
    try:
        cwd_path = Path.cwd() / ".env"
        paths.append(cwd_path)
    except Exception:
        pass
    try:
        repo_path = Path(__file__).resolve().parent.parent / ".env"
        if repo_path not in paths:
            paths.append(repo_path)
    except Exception:
        pass
    return paths


def _dotenv_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_dotenv_path(path: Path | str | None) -> Path | None:
    if path is not None:
        return Path(path).expanduser()
    env_path = (os.environ.get(_DOTENV_ENV_FILE) or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    for candidate in dotenv_search_paths():
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _parse_dotenv_value(raw: str) -> tuple[bool, str]:
    """Parse a simple .env value; returns ``(ok, value)`` without expansion."""
    text = raw.strip()
    if not text:
        return True, ""
    if text[0] == '"':
        out: list[str] = []
        i = 1
        closed = False
        while i < len(text):
            ch = text[i]
            if ch == "\\" and i + 1 < len(text):
                nxt = text[i + 1]
                mapping = {"n": "\n", "r": "\r", "t": "\t",
                           "\\": "\\", '"': '"'}
                out.append(mapping.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                closed = True
                i += 1
                break
            out.append(ch)
            i += 1
        if not closed:
            return False, ""
        rest = text[i:].strip()
        if rest and not rest.startswith("#"):
            return False, ""
        return True, "".join(out)
    if text[0] == "'":
        end = text.find("'", 1)
        if end < 0:
            return False, ""
        rest = text[end + 1:].strip()
        if rest and not rest.startswith("#"):
            return False, ""
        return True, text[1:end]
    # Unquoted: a # preceded by whitespace starts an inline comment.
    cut = len(text)
    for i, ch in enumerate(text):
        if ch == "#" and (i == 0 or text[i - 1].isspace()):
            cut = i
            break
    value = text[:cut].rstrip()
    return True, value


def _log_dotenv(event: str, data: dict[str, Any], *,
                level: int = logging.DEBUG) -> None:
    _log_settings(event, data, level=level)


def load_dotenv(path: Path | str | None = None, *, override: bool = False,
                force: bool = False) -> list[str]:
    """Safely load allowed ``KEY=VALUE`` entries from a local ``.env`` file.

    Returns only the names of keys whose values were loaded (never values).
    Values are not executed, expanded or substituted; comments, blank lines,
    an optional ``export`` prefix and basic single/double quoting are
    supported.  Existing non-empty environment variables are preserved unless
    ``override=True``.  Automatic loading skips test runs (``unittest`` in
    ``sys.modules``) unless ``force=True``; ``OPENSKYDIVE_NO_DOTENV=1`` always
    opts out (even with ``force=True``).
    """
    if _dotenv_truthy(os.environ.get(_DOTENV_OPT_OUT)):
        return []
    if not force:
        try:
            if "unittest" in sys.modules:
                return []
        except Exception:
            pass

    target = _resolve_dotenv_path(path)
    if target is None:
        _log_dotenv("dotenv_missing",
                    {"path": "", "exists": False, "loaded_keys": []})
        return []
    path_text = _safe_log_endpoint(str(target))
    try:
        raw_bytes = target.read_bytes()
    except FileNotFoundError:
        _log_dotenv("dotenv_missing",
                    {"path": path_text, "exists": False, "loaded_keys": []})
        return []
    except OSError:
        _log_dotenv("dotenv_unreadable",
                    {"path": path_text, "exists": False, "loaded_keys": []},
                    level=logging.WARNING)
        return []
    try:
        if len(raw_bytes) > 1024 * 1024:
            _log_dotenv("dotenv_too_large",
                        {"path": path_text, "limit": 1024 * 1024})
            return []
        text = raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        return []

    loaded: list[str] = []
    skipped_existing: list[str] = []
    ignored_keys: list[str] = []
    malformed_lines = 0
    for lineno, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export"):].lstrip()
        if "=" not in line:
            malformed_lines += 1
            continue
        raw_key, raw_value = line.split("=", 1)
        key = raw_key.strip()
        if not key:
            malformed_lines += 1
            continue
        valid_key = (
            (key[0].isalpha() or key[0] == "_")
            and all(ch.isalnum() or ch == "_" for ch in key[1:])
            and key.isascii()
        )
        if not valid_key:
            malformed_lines += 1
            continue
        if key not in DOTENV_ALLOWED_KEYS:
            if key not in ignored_keys:
                ignored_keys.append(key)
            continue
        ok, value = _parse_dotenv_value(raw_value)
        if not ok:
            malformed_lines += 1
            continue
        existing = os.environ.get(key)
        if not override and existing is not None and existing != "":
            if key not in skipped_existing:
                skipped_existing.append(key)
            continue
        os.environ[key] = value
        if key not in loaded:
            loaded.append(key)
        if key.endswith(("_API_KEY", "_TOKEN", "_SECRET", "_KEY")):
            try:
                _logging_utils.remember_secret(value)
            except Exception:
                pass
    _log_dotenv("dotenv_loaded", {
        "path": path_text,
        "exists": True,
        "loaded_keys": sorted(loaded),
        "loaded_count": len(loaded),
        "skipped_existing": sorted(skipped_existing),
        "ignored_keys": sorted(ignored_keys),
        "malformed_lines": malformed_lines,
        "override": bool(override),
    }, level=logging.INFO if loaded else logging.DEBUG)
    return loaded


def _autoload_dotenv() -> list[str]:
    global _DOTENV_AUTOLOAD_DONE
    if _DOTENV_AUTOLOAD_DONE:
        return []
    with _DOTENV_AUTOLOAD_LOCK:
        if _DOTENV_AUTOLOAD_DONE:
            return []
        try:
            loaded = load_dotenv(force=False)
        except Exception:
            loaded = []
        _DOTENV_AUTOLOAD_DONE = True
        return loaded


# ---------------------------------------------------------------------------
# Path / persistence


def config_path() -> Path:
    override = (os.environ.get("OPENSKYDIVE_CONFIG") or "").strip()
    if override:
        return Path(override).expanduser()
    try:
        under_unittest = "unittest" in sys.modules
    except Exception:
        under_unittest = False
    if under_unittest:
        # Keep test runs isolated from a developer's real saved settings
        # unless the test explicitly points OPENSKYDIVE_CONFIG somewhere.
        # Mirrors automatic .env loading, which also skips under unittest.
        return (Path(tempfile.gettempdir())
                / f"openskydive-unittest-{os.getpid()}" / "config.json")
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "openskydive" / "config.json"


def _read_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    if len(raw) > MAX_SETTINGS_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _normalize_loaded(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(data, dict):
        return out
    for key in SAFE_FIELDS:
        if key not in data:
            continue
        value = data[key]
        if key in ("stream", "allow_mock"):
            if isinstance(value, bool):
                out[key] = value
            continue
        if not isinstance(value, str):
            continue
        value = value.strip()
        if key == "backend" and value not in BACKENDS:
            continue
        if key == "provider_preset" and value not in PROVIDER_PRESETS:
            continue
        if key == "reasoning_effort" and value not in REASONING_EFFORTS:
            value = "none"
        if key == "stt" and value not in STT_BACKENDS:
            value = "auto"
        if key in ("verifier", "decider") and not value:
            value = "off"
        out[key] = value
    api_key = data.get("api_key")
    if isinstance(api_key, str):
        out["api_key"] = api_key.strip()
    return out


_SETTINGS_LOAD_LOG_LOCK = threading.Lock()
_LAST_SETTINGS_LOAD_LOG: tuple[Any, ...] | None = None


def load_settings(path: Path | str | None = None) -> dict[str, Any]:
    """Load saved settings merged over defaults (never raises on bad file)."""
    global _LAST_SETTINGS_LOAD_LOG
    _autoload_dotenv()
    target = Path(path).expanduser() if path is not None else config_path()
    raw = _read_file(target)
    settings = _normalize_loaded(raw)
    if _logging_active():
        try:
            fields = _settings_log_fields(settings)
            source = "saved" if raw else "defaults"
            try:
                exists = target.is_file()
            except OSError:
                exists = False
            path_text = _safe_log_endpoint(str(target))
            data = {
                "path": path_text,
                "exists": bool(exists),
                "source": source,
                "fields_present": sorted(
                    key for key, value in settings.items()
                    if key != "api_key" and value not in (None, "", False)),
                **fields,
            }
            sig = (
                path_text, source, exists,
                json.dumps(fields, sort_keys=True, default=str),
            )
            with _SETTINGS_LOAD_LOG_LOCK:
                if sig != _LAST_SETTINGS_LOAD_LOG:
                    _LAST_SETTINGS_LOAD_LOG = sig
                    _log_settings("settings_load", data, level=logging.DEBUG)
        except Exception:
            pass
    return settings


def _validate_http_url(value: str, *, field: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{field} must be a string")
    value = value.strip()
    if not value:
        return ""
    if len(value) > 2048 or any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        raise SettingsError(f"{field} is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise SettingsError(f"{field} is invalid") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise SettingsError(f"{field} must be an http(s) URL with a host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SettingsError(f"{field} must not contain credentials")
    if port is not None and not (1 <= port <= 65535):
        raise SettingsError(f"{field} port is invalid")
    return value.rstrip("/")


def _validate_ws_url(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if len(value) > 2048 or any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        raise SettingsError("dexter_url is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise SettingsError("dexter_url is invalid") from exc
    if parsed.scheme.lower() != "ws" or not parsed.hostname:
        raise SettingsError("dexter_url must be a ws:// URL with a host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SettingsError("dexter_url must not contain credentials")
    if parsed.hostname.lower() not in ("127.0.0.1", "localhost", "::1"):
        raise SettingsError("dexter_url must point to loopback")
    if port is not None and not (1 <= port <= 65535):
        raise SettingsError("dexter_url port is invalid")
    return value


def _validate_component_spec(value: Any, field: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        return "off"
    lowered = cleaned.lower()
    if lowered == "off":
        return "off"
    if lowered in allowed:
        return lowered
    # Allow model suffix for openai-compatible / ollaya.
    if ":" in cleaned:
        prefix, suffix = cleaned.split(":", 1)
        if prefix.lower() in allowed and suffix.strip():
            if any(ch.isspace() or ord(ch) < 0x20 for ch in suffix):
                raise SettingsError(f"{field} model must not contain whitespace")
            if len(suffix) > 200:
                raise SettingsError(f"{field} model is too long")
            return f"{prefix.lower()}:{suffix.strip()}"
        raise SettingsError(f"unknown {field} spec")
    raise SettingsError(f"unknown {field} spec")


def _validate_model_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{field} must be a string")
    cleaned = value.strip()
    if len(cleaned) > 200 or any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise SettingsError(f"{field} is invalid")
    return cleaned


def _validate_api_key(value: Any) -> str:
    if not isinstance(value, str):
        raise SettingsError("api_key must be a string")
    cleaned = value.strip()
    if len(cleaned) > 4096:
        raise SettingsError("api_key is too long")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise SettingsError("api_key contains invalid characters")
    return cleaned


_FIELD_ALIASES = {
    "backend": "backend",
    "providerPreset": "provider_preset",
    "provider_preset": "provider_preset",
    "preset": "provider_preset",
    "baseUrl": "base_url",
    "base_url": "base_url",
    "apiKey": "api_key",
    "api_key": "api_key",
    "clearApiKey": "clear_api_key",
    "clear_api_key": "clear_api_key",
    "model": "model",
    "reasoningEffort": "reasoning_effort",
    "reasoning_effort": "reasoning_effort",
    "thinking": "reasoning_effort",
    "stream": "stream",
    "allowMock": "allow_mock",
    "allow_mock": "allow_mock",
    "dexterUrl": "dexter_url",
    "dexter_url": "dexter_url",
    "verifier": "verifier",
    "verifierModel": "verifier_model",
    "verifier_model": "verifier_model",
    "decider": "decider",
    "deciderModel": "decider_model",
    "decider_model": "decider_model",
    "stt": "stt",
    "stt_backend": "stt",
    "sttBackend": "stt",
}


def validate_update(payload: dict[str, Any],
                    current: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge and strictly validate a settings update payload.

    Unknown keys, wrong types, invalid specs/URLs and invalid choices raise
    :class:`SettingsError` with a safe message (never echoing secrets).
    """
    if not isinstance(payload, dict):
        raise SettingsError("settings payload must be a JSON object")
    base = dict(DEFAULT_SETTINGS if current is None else current)
    out = {key: base.get(key, DEFAULT_SETTINGS[key]) for key in DEFAULT_SETTINGS}
    clear_key = False
    provided_key: str | None = None
    for raw_key, value in payload.items():
        if raw_key not in _FIELD_ALIASES:
            raise SettingsError(f"unknown settings field: {raw_key!r}")
        key = _FIELD_ALIASES[raw_key]
        if key == "clear_api_key":
            if type(value) is not bool:
                raise SettingsError("clear_api_key must be a boolean")
            clear_key = value
            continue
        if key == "api_key":
            provided_key = _validate_api_key(value)
            continue
        if key in ("stream", "allow_mock"):
            if type(value) is not bool:
                raise SettingsError(f"{key} must be a boolean")
            out[key] = value
            continue
        if not isinstance(value, str):
            raise SettingsError(f"{key} must be a string")
        cleaned = value.strip()
        if key == "backend":
            lowered = cleaned.lower()
            if lowered not in BACKENDS:
                raise SettingsError(f"unknown backend: {cleaned!r}")
            out["backend"] = lowered
        elif key == "provider_preset":
            lowered = cleaned.lower()
            if lowered not in PROVIDER_PRESETS:
                raise SettingsError(f"unknown provider preset: {cleaned!r}")
            out["provider_preset"] = lowered
        elif key == "base_url":
            out["base_url"] = _validate_http_url(cleaned, field="base_url")
        elif key == "model":
            out["model"] = _validate_model_text(cleaned, "model")
        elif key == "reasoning_effort":
            lowered = cleaned.lower()
            if lowered not in REASONING_EFFORTS:
                raise SettingsError(
                    "reasoning_effort must be one of: "
                    + ", ".join(REASONING_EFFORTS))
            out["reasoning_effort"] = lowered
        elif key == "dexter_url":
            out["dexter_url"] = _validate_ws_url(cleaned)
        elif key == "verifier":
            out["verifier"] = _validate_component_spec(
                cleaned, "verifier", ("heuristic", "openai-compatible", "ollaya"))
        elif key == "decider":
            out["decider"] = _validate_component_spec(
                cleaned, "decider",
                ("local", "openai-compatible", "ollaya"))
        elif key == "verifier_model":
            out["verifier_model"] = _validate_model_text(
                cleaned, "verifier_model")
        elif key == "decider_model":
            out["decider_model"] = _validate_model_text(
                cleaned, "decider_model")
        elif key == "stt":
            lowered = cleaned.lower()
            if lowered not in STT_BACKENDS:
                raise SettingsError("stt must be one of: auto, hex, whisper")
            out["stt"] = lowered

    # Defaults/preset normalization.
    if out["provider_preset"] == OPENCODE_GO_PRESET:
        if not out.get("base_url"):
            out["base_url"] = OPENCODE_GO_BASE_URL
        if not out.get("model"):
            out["model"] = DEFAULT_MODEL
    elif out["provider_preset"] == "dexter":
        out["backend"] = "dexter" if out["backend"] == "auto" else out["backend"]
    elif out["provider_preset"] == "openai-compatible":
        if not out.get("model"):
            out["model"] = DEFAULT_MODEL
    if not out.get("model"):
        out["model"] = DEFAULT_MODEL

    if clear_key:
        out["api_key"] = ""
    elif provided_key is not None:
        # Empty string from an untouched password field leaves a saved key in
        # place; use clear_api_key=true to explicitly remove it.
        if provided_key:
            out["api_key"] = provided_key
        elif not out.get("api_key"):
            out["api_key"] = ""
    elif not isinstance(out.get("api_key"), str):
        out["api_key"] = ""
    return out


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    body = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp",
                                    dir=str(parent))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def save_settings(settings: dict[str, Any],
                  path: Path | str | None = None) -> dict[str, Any]:
    """Validate/normalize settings and atomically persist them (0600)."""
    _autoload_dotenv()
    target = Path(path).expanduser() if path is not None else config_path()
    path_text = _safe_log_endpoint(str(target))
    try:
        normalized = validate_update(settings, current=dict(DEFAULT_SETTINGS))
    except Exception as exc:
        if _logging_active():
            try:
                _logging_utils.log_event(
                    "config", "settings_save_error", {
                        "path": path_text,
                        "stage": "validate",
                        "error": _logging_utils.redact(
                            f"{type(exc).__name__}: {exc}"),
                    }, level=logging.WARNING, component="settings")
            except Exception:
                pass
        raise
    try:
        _atomic_write(target, normalized)
    except Exception as exc:
        if _logging_active():
            try:
                _logging_utils.log_event(
                    "config", "settings_save_error", {
                        "path": path_text,
                        "stage": "write",
                        "error": _logging_utils.redact(
                            f"{type(exc).__name__}: {exc}"),
                    }, level=logging.ERROR, component="settings")
            except Exception:
                pass
        raise
    _log_settings("settings_save", {
        "path": path_text,
        "status": "ok",
        "fields_present": sorted(
            key for key, value in normalized.items()
            if key != "api_key" and value not in (None, "", False)),
        **_settings_log_fields(normalized),
    }, level=logging.INFO)
    return normalized


def has_env_api_key() -> bool:
    _autoload_dotenv()
    return bool((os.environ.get("OPENCODE_API_KEY")
                 or os.environ.get("OPENAI_API_KEY") or "").strip())


_RESOLVE_KEY_LOG_LOCK = threading.Lock()
_LAST_RESOLVE_KEY_LOG: tuple[Any, ...] | None = None


def resolve_api_key_with_source(settings: dict[str, Any], *,
                                prefer_env: bool = False) -> tuple[str, str]:
    """Resolve the active API key and its safe source label.

    Precedence: stored/saved key (or CLI/env effective value), env key,
    then auto-reused OpenCode login token (never persisted).  Auto fallback
    is only consulted when neither stored nor env key is available.
    """
    global _LAST_RESOLVE_KEY_LOG
    _autoload_dotenv()
    env_key = (os.environ.get("OPENCODE_API_KEY")
               or os.environ.get("OPENAI_API_KEY") or "").strip()
    stored = str(settings.get("api_key") or "").strip()
    if prefer_env:
        if env_key:
            return _log_key_resolution(env_key, "env", prefer_env)
        if stored:
            return _log_key_resolution(stored, "saved", prefer_env)
    else:
        if stored:
            return _log_key_resolution(stored, "saved", prefer_env)
        if env_key:
            return _log_key_resolution(env_key, "env", prefer_env)
    try:
        auto = load_opencode_go_key()
    except Exception:
        auto = None
    if auto:
        token, detail = auto
        return _log_key_resolution(token, str(detail or "opencode-auth"),
                                   prefer_env)
    return _log_key_resolution("", "none", prefer_env)


def _log_key_resolution(token: str, source: str,
                        prefer_env: bool) -> tuple[str, str]:
    global _LAST_RESOLVE_KEY_LOG
    if _logging_active():
        try:
            label = str(source).split(":", 1)[0] if source else "none"
            sig = (bool(token), label, bool(prefer_env))
            with _RESOLVE_KEY_LOG_LOCK:
                if sig != _LAST_RESOLVE_KEY_LOG:
                    _LAST_RESOLVE_KEY_LOG = sig
                    _log_settings("api_key_resolve", {
                        "has_key": bool(token),
                        "source": label,
                        "prefer_env": bool(prefer_env),
                    }, level=logging.DEBUG)
        except Exception:
            pass
    return token, source


def resolve_api_key(settings: dict[str, Any], *, prefer_env: bool = False) -> str:
    return resolve_api_key_with_source(settings, prefer_env=prefer_env)[0]


def _dexter_managed(url: str) -> bool:
    """True when ``url`` is the locally-managed Dexter server port.

    The managed systemd service may be stopped (idle-unloaded) at provider
    build time; resolve_provider("planned") starts it on demand. Treating
    that endpoint as usable lets ``auto`` prefer Dexter grounding instead of
    falling back to per-step LLM calls.
    """
    if not url:
        return False
    try:
        from .providers import _dexter_lifecycle_for
        return _dexter_lifecycle_for(url) is not None
    except Exception:
        return False


def _dexter_reachable(url: str, timeout: float = 0.25) -> bool:
    if not url:
        return False
    try:
        from .server_lifecycle import port_ready
        return bool(port_ready(url, timeout=timeout))
    except Exception:
        return False


def safe_settings(settings: dict[str, Any],
                  *, settings_path: Path | str | None = None) -> dict[str, Any]:
    """Public/safe settings view: never includes the raw API key."""
    normalized = _normalize_loaded(settings)
    out: dict[str, Any] = {key: normalized.get(key) for key in SAFE_FIELDS}
    _key, key_source = resolve_api_key_with_source(normalized)
    has_key = bool(_key)
    source_label = key_source.split(":", 1)[0] if key_source else "none"
    out["hasApiKey"] = has_key
    out["apiKeyMasked"] = "••••••••" if has_key else ""
    out["apiKeySource"] = source_label
    out["apiKeySourceDetail"] = key_source
    out["defaultModel"] = DEFAULT_MODEL
    out["defaultModelLabel"] = DEFAULT_MODEL_LABEL
    out["opencodeGoBaseUrl"] = OPENCODE_GO_BASE_URL
    out["fallbackModels"] = list(OPENCODE_GO_FALLBACK_MODELS)
    out["modelMetadata"] = {
        model: dict(_MODEL_METADATA.get(model, {}))
        for model in OPENCODE_GO_FALLBACK_MODELS
    }
    out["options"] = {
        "backends": list(UI_BACKENDS),
        "providerPresets": list(PROVIDER_PRESETS),
        "reasoningEfforts": list(REASONING_EFFORTS),
        "sttBackends": list(STT_BACKENDS),
        "verifiers": list(VERIFIER_MODES),
        "deciders": list(DECIDER_MODES),
    }
    try:
        target = (Path(settings_path).expanduser() if settings_path is not None
                  else config_path())
        out["configPath"] = str(target)
    except Exception:
        out["configPath"] = ""
    return out


# ---------------------------------------------------------------------------
# Startup merge: CLI explicit > env > saved config > defaults


def effective_settings(cli: dict[str, Any] | None = None,
                       *, saved: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve effective startup settings from saved config, env and CLI.

    ``cli`` contains only explicitly supplied CLI values (None = omitted).
    Environment overrides map onto the existing variable names:
    OPENSKYDIVE_BACKEND, OPENCODE_API_KEY/OPENAI_API_KEY, OPENAI_BASE_URL,
    OPENAI_MODEL/OPENSKYDIVE_MODEL, OPENSKYDIVE_DEXTER_WS_URL,
    OPENSKYDIVE_VERIFIER, OPENSKYDIVE_DECIDER, OPENSKYDIVE_GUI_STT and
    OPENSKYDIVE_REASONING_EFFORT / OPENSKYDIVE_STREAM.
    """
    _autoload_dotenv()
    merged = dict(DEFAULT_SETTINGS if saved is None else saved)
    for key in DEFAULT_SETTINGS:
        merged.setdefault(key, DEFAULT_SETTINGS[key])
    env = os.environ
    env_key = (env.get("OPENCODE_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
    if env_key:
        merged["api_key"] = env_key
    if env.get("OPENSKYDIVE_BACKEND", "").strip():
        merged["backend"] = env["OPENSKYDIVE_BACKEND"].strip().lower()
    if env.get("OPENAI_BASE_URL", "").strip():
        merged["base_url"] = env["OPENAI_BASE_URL"].strip().rstrip("/")
    env_model = (env.get("OPENSKYDIVE_MODEL", "").strip()
                 or env.get("OPENAI_MODEL", "").strip())
    if env_model:
        merged["model"] = env_model
    if env.get("OPENSKYDIVE_DEXTER_WS_URL", "").strip():
        merged["dexter_url"] = env["OPENSKYDIVE_DEXTER_WS_URL"].strip()
    if "OPENSKYDIVE_VERIFIER" in env:
        merged["verifier"] = env.get("OPENSKYDIVE_VERIFIER", "")
        merged["verifier_model"] = ""
    if "OPENSKYDIVE_DECIDER" in env:
        merged["decider"] = env.get("OPENSKYDIVE_DECIDER", "")
        merged["decider_model"] = ""
    if env.get("OPENSKYDIVE_GUI_STT", "").strip():
        merged["stt"] = env["OPENSKYDIVE_GUI_STT"].strip().lower()
    if env.get("OPENSKYDIVE_REASONING_EFFORT", "").strip():
        merged["reasoning_effort"] = env["OPENSKYDIVE_REASONING_EFFORT"].strip().lower()
    if env.get("OPENSKYDIVE_STREAM", "").strip():
        stream_raw = env["OPENSKYDIVE_STREAM"].strip().lower()
        if stream_raw in ("0", "false", "off", "no"):
            merged["stream"] = False
        elif stream_raw in ("1", "true", "on", "yes"):
            merged["stream"] = True
    allow_env = env.get("OPENSKYDIVE_ALLOW_MOCK", "").strip().lower()
    if allow_env in ("1", "true", "on", "yes"):
        merged["allow_mock"] = True
    elif allow_env in ("0", "false", "off", "no"):
        merged["allow_mock"] = False

    overrides = cli or {}
    for key, value in overrides.items():
        if value is None:
            continue
        if key in ("verifier", "decider"):
            merged[key] = value
            merged[f"{key}_model"] = ""
        elif key in ("stream", "allow_mock"):
            if isinstance(value, bool):
                merged[key] = value
        elif key in DEFAULT_SETTINGS:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Building live providers / verifier / decider from settings

_ENV_LOCK = threading.RLock()


@contextlib.contextmanager
def _patched_env(updates: dict[str, str | None]):
    with _ENV_LOCK:
        saved: dict[str, str | None] = {k: os.environ.get(k) for k in updates}
        try:
            for key, value in updates.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _effective_base(settings: dict[str, Any]) -> str:
    base = str(settings.get("base_url") or "").strip().rstrip("/")
    if base:
        return base
    if settings.get("provider_preset") == OPENCODE_GO_PRESET:
        return OPENCODE_GO_BASE_URL
    return (os.environ.get("OPENAI_BASE_URL") or
            "https://api.openai.com/v1").rstrip("/")


def _effective_model(settings: dict[str, Any]) -> str:
    model = str(settings.get("model") or "").strip()
    if model:
        return model
    if settings.get("provider_preset") == OPENCODE_GO_PRESET:
        return DEFAULT_MODEL
    return (os.environ.get("OPENAI_MODEL") or os.environ.get("OPENSKYDIVE_MODEL")
            or DEFAULT_MODEL).strip()


def _apply_provider_options(provider: Any, settings: dict[str, Any]) -> None:
    """Propagate stream/reasoning settings to provider children that accept it."""
    if provider is None:
        return
    stream = bool(settings.get("stream", True))
    effort = str(settings.get("reasoning_effort") or "none")
    seen: set[int] = set()

    def walk(p: Any, depth: int = 0) -> None:
        if p is None or depth > 6 or id(p) in seen:
            return
        seen.add(id(p))
        name = str(getattr(p, "name", "") or "")
        if hasattr(p, "stream") or name == "openai-compatible":
            try:
                setattr(p, "stream", stream)
            except Exception:
                pass
        if hasattr(p, "reasoning_effort") or name == "openai-compatible":
            try:
                setattr(p, "reasoning_effort", effort)
            except Exception:
                pass
        for attr in ("llm", "realtime"):
            walk(getattr(p, attr, None), depth + 1)
        for sub in getattr(p, "providers", None) or []:
            walk(sub, depth + 1)

    walk(provider)


def build_provider(settings: dict[str, Any]):
    """Build ``(provider, notice)`` from settings via public resolvers."""
    _autoload_dotenv()
    backend = str(settings.get("backend") or "auto").strip().lower()
    preset = str(settings.get("provider_preset") or OPENCODE_GO_PRESET)
    key, key_source = resolve_api_key_with_source(settings, prefer_env=False)
    base = _effective_base(settings)
    model = _effective_model(settings)
    dexter_url = str(settings.get("dexter_url") or "").strip()

    chosen = backend
    try:
        if backend == "auto":
            if preset == "dexter":
                chosen = "dexter"
            elif preset in ("planned", "hybrid"):
                chosen = preset
            elif key:
                # Match resolve_provider("auto"): prefer planned+Dexter grounding
                # when a Dexter endpoint is usable or locally managed (the
                # managed service can be started on demand), else LLM-only.
                if dexter_url and (_dexter_reachable(dexter_url)
                                   or _dexter_managed(dexter_url)):
                    chosen = "planned"
                else:
                    chosen = "openai-compatible"
            else:
                chosen = "mock"

        updates: dict[str, str | None] = {
            "OPENAI_API_KEY": key,
            "OPENAI_BASE_URL": base,
            "OPENAI_MODEL": model,
        }
        if chosen in ("dexter", "planned", "hybrid", "fallback") and dexter_url:
            updates["OPENSKYDIVE_DEXTER_WS_URL"] = dexter_url
        with _patched_env(updates):
            provider, notice = resolve_provider(chosen)
        _apply_provider_options(provider, settings)
        if key_source == "opencode-auth":
            label = "OpenCode Go (OpenCode login)"
        elif key_source.startswith("opencode-auth"):
            label = "OpenCode Go (OpenCode login)"
        else:
            label = ""
        if label and chosen != "mock" and label not in str(notice):
            notice = f"{notice} [{label}]"
    except Exception as exc:
        _log_settings("provider_build_error", {
            "status": "error",
            "backend": backend,
            "provider_preset": preset,
            "chosen": chosen,
            "base_url": _safe_log_endpoint(base),
            "model": model,
            "dexter_url": _safe_log_endpoint(dexter_url),
            "has_api_key": bool(key),
            "key_source": str(key_source).split(":", 1)[0],
            "error": _logging_utils.redact(
                f"{type(exc).__name__}: {exc}", extra_secrets=(key,)),
        }, level=logging.ERROR)
        raise
    _log_settings("provider_build", {
        "status": "ok",
        "backend": backend,
        "provider_preset": preset,
        "chosen": chosen,
        "provider": str(getattr(provider, "name", "") or type(provider).__name__),
        "base_url": _safe_log_endpoint(base),
        "model": model,
        "dexter_url": _safe_log_endpoint(dexter_url),
        "has_api_key": bool(key),
        "key_source": str(key_source).split(":", 1)[0],
        "notice": _logging_utils.redact(str(notice)),
    }, level=logging.INFO)
    return provider, notice


def build_verifier(settings: dict[str, Any]):
    _autoload_dotenv()
    spec = str(settings.get("verifier") or "off").strip()
    if not spec or spec.lower() == "off":
        return None
    model_field = str(settings.get("verifier_model") or "").strip()
    key = resolve_api_key(settings, prefer_env=False)
    base = _effective_base(settings)
    effective_model = _effective_model(settings)
    # For openai-compatible verifiers verifier_model overrides the verifier
    # model; for Ollaya it selects the local Ollaya vision model (d1:3b-vision
    # default) while rejections escalate to the configured planner model.
    model = model_field or effective_model
    try:
        if spec.lower() in ("heuristic", "local"):
            verifier = resolve_verifier(spec.lower())
        elif spec.lower().startswith("openai-compatible"):
            verifier = resolve_verifier(
                spec, api_key=key, base_url=base,
                model=model if spec.lower() == "openai-compatible" else None)
        elif spec.lower() == "ollaya" or spec.lower().startswith("ollaya:"):
            local_spec = spec
            if spec.lower() == "ollaya" and model_field:
                local_spec = f"ollaya:{model_field}"
            verifier = resolve_verifier(local_spec)
            if key:
                # Local Ollaya d1 is the fast primary; an ambiguous/negative
                # verdict escalates once to the configured LLM vision
                # verifier (same OpenCode Go key/planner model) to avoid false
                # negatives on valid static screens.
                try:
                    fallback = OpenAICompatibleVerifier(
                        api_key=key, base_url=base, model=effective_model)
                    verifier = EscalatingVerifier(verifier, fallback)
                except Exception:
                    pass
        else:
            verifier = resolve_verifier(spec)
    except Exception as exc:
        _log_settings("verifier_build_error", {
            "status": "error",
            "spec": spec,
            "base_url": _safe_log_endpoint(base),
            "model": model,
            "has_api_key": bool(key),
            "error": _logging_utils.redact(
                f"{type(exc).__name__}: {exc}", extra_secrets=(key,)),
        }, level=logging.ERROR)
        raise
    _log_settings("verifier_build", {
        "status": "ok",
        "spec": spec,
        "verifier": _component_log_label(verifier),
        "base_url": _safe_log_endpoint(base),
        "model": model,
        "has_api_key": bool(key),
    })
    return verifier


def _component_log_label(component: Any) -> str:
    if component is None:
        return "off"
    try:
        name = getattr(component, "backend", None) or getattr(
            component, "name", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:
        pass
    return type(component).__name__


def build_decider(settings: dict[str, Any]):
    from .decide import resolve_decider

    _autoload_dotenv()
    spec = str(settings.get("decider") or "off").strip()
    if not spec or spec.lower() == "off":
        return None
    model_field = str(settings.get("decider_model") or "").strip()
    key = resolve_api_key(settings, prefer_env=False)
    base = _effective_base(settings)
    model = model_field or _effective_model(settings)
    lowered = spec.lower()
    try:
        if lowered == "local":
            decider = resolve_decider("local")
        elif lowered.startswith("openai-compatible"):
            with _patched_env({
                "OPENAI_API_KEY": key,
                "OPENAI_BASE_URL": base,
                "OPENAI_MODEL": model,
            }):
                decider = resolve_decider(spec.lower())
        elif lowered.startswith("ollaya"):
            if lowered == "ollaya" and model_field:
                decider = resolve_decider(f"ollaya:{model_field}")
            elif lowered == "ollaya" and str(settings.get("provider_preset")) == OPENCODE_GO_PRESET:
                # Keep Ollaya's own local default model unless the user chose one.
                decider = resolve_decider("ollaya")
            else:
                decider = resolve_decider(spec.lower())
        else:
            decider = resolve_decider(spec.lower())
    except Exception as exc:
        _log_settings("decider_build_error", {
            "status": "error",
            "spec": spec,
            "base_url": _safe_log_endpoint(base),
            "model": model,
            "has_api_key": bool(key),
            "error": _logging_utils.redact(
                f"{type(exc).__name__}: {exc}", extra_secrets=(key,)),
        }, level=logging.ERROR)
        raise
    _log_settings("decider_build", {
        "status": "ok",
        "spec": spec,
        "decider": _component_log_label(decider),
        "base_url": _safe_log_endpoint(base),
        "model": model,
        "has_api_key": bool(key),
    })
    return decider


def build_components(settings: dict[str, Any]) -> dict[str, Any]:
    """Build provider, verifier and decider without touching the session."""
    provider, notice = build_provider(settings)
    verifier = build_verifier(settings)
    decider = build_decider(settings)
    return {
        "provider": provider,
        "provider_notice": notice,
        "verifier": verifier,
        "decider": decider,
    }


def _wire_provider_to_session(session: Any, provider: Any) -> None:
    try:
        lister = getattr(getattr(session, "input_backend", None),
                         "list_windows", None)
        if lister is None or provider is None:
            return
        seen: set[int] = set()

        def walk(p: Any, depth: int = 0) -> None:
            if p is None or depth > 6 or id(p) in seen:
                return
            seen.add(id(p))
            try:
                p.window_lister = lister
            except Exception:
                pass
            for attr in ("llm", "realtime"):
                walk(getattr(p, attr, None), depth + 1)
            for sub in getattr(p, "providers", None) or []:
                walk(sub, depth + 1)

        walk(provider)
    except Exception:
        pass


def _clear_provider_caches(provider: Any) -> None:
    try:
        clearer = getattr(provider, "clear_caches", None)
        if callable(clearer):
            clearer()
    except Exception:
        pass


def apply_to_session(session: Any, settings: dict[str, Any],
                     components: dict[str, Any] | None = None) -> dict[str, Any]:
    """Swap provider/verifier/decider on an idle session (caller checks idle).

    Returns the built components; does not persist settings.
    """
    _autoload_dotenv()
    old_provider = getattr(session, "provider", None)
    old_name = _component_log_label(old_provider)
    try:
        built = components if components is not None else build_components(settings)
    except Exception as exc:
        _log_settings("settings_apply_error", {
            "status": "error",
            "stage": "build",
            "old_provider": old_name,
            "error": _logging_utils.redact(
                f"{type(exc).__name__}: {exc}",
                extra_secrets=(str(settings.get("api_key") or ""),)),
            **_settings_log_fields(settings),
        }, level=logging.ERROR)
        raise
    new_provider = built["provider"]
    _clear_provider_caches(old_provider)
    session.provider = new_provider
    _wire_provider_to_session(session, new_provider)
    cfg = getattr(session, "config", None)
    if cfg is not None:
        try:
            cfg.decider = built["decider"]
        except Exception:
            pass
        try:
            cfg.verifier = built["verifier"]
        except Exception:
            pass
    sync = getattr(session, "_sync_provider_mode_hint", None)
    if callable(sync):
        try:
            sync()
        except Exception:
            pass
    # Live STT backend selection for the GUI listener/transcriber.
    stt = str(settings.get("stt") or "auto").strip().lower()
    if stt in STT_BACKENDS:
        os.environ["OPENSKYDIVE_GUI_STT"] = stt
    _log_settings("settings_apply", {
        "status": "ok",
        "old_provider": old_name,
        "provider": _component_log_label(new_provider),
        "provider_notice": _logging_utils.redact(
            str(built.get("provider_notice") or "")),
        "verifier": _component_log_label(built.get("verifier")),
        "decider": _component_log_label(built.get("decider")),
        "stt": stt if stt in STT_BACKENDS else "auto",
        **_settings_log_fields(settings),
    }, level=logging.INFO)
    return built


# ---------------------------------------------------------------------------
# Server-side model catalog fetch + Dexter connection test


def _extract_model_entries(payload: Any) -> list[str]:
    entries: list[Any] = []
    if isinstance(payload, dict):
        for key in ("data", "models"):
            value = payload.get(key)
            if isinstance(value, list):
                entries = value
                break
    elif isinstance(payload, list):
        entries = payload
    out: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            model_id = entry.strip()
        elif isinstance(entry, dict):
            model_id = str(entry.get("id") or entry.get("name") or "").strip()
        else:
            model_id = ""
        if not model_id or len(model_id) > 200:
            continue
        if any(ord(ch) < 0x20 or ch.isspace() for ch in model_id):
            continue
        if model_id not in seen:
            seen.add(model_id)
            out.append(model_id)
    return out


def fetch_models(base_url: str, api_key: str = "", *,
                 timeout: float = MODELS_TIMEOUT_S,
                 transport: Callable[[urllib.request.Request, float], Any] | None = None
                 ) -> list[str]:
    """Fetch model IDs from ``{base_url}/models`` server-side.

    Never logs or includes the API key in errors. Raises SettingsError with
    a redacted message on failure.
    """
    _autoload_dotenv()
    started = time.monotonic()
    base = OPENCODE_GO_BASE_URL
    endpoint = _safe_log_endpoint(base + "/models", api_key)
    try:
        base = _validate_http_url(str(base_url or ""), field="base_url")
        if not base:
            base = OPENCODE_GO_BASE_URL
        url = base.rstrip("/") + "/models"
        endpoint = _safe_log_endpoint(url, api_key)
        headers = {
            "Accept": "application/json",
            "User-Agent": "OpenSkydive/1.0",
            # Keep the same session id header as chat requests; harmless for
            # gateways that ignore it and required by some OpenCode endpoints.
            "x-opencode-session": _MODELS_SESSION_ID,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            if transport is not None:
                raw = transport(request, timeout)
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8", "replace")
                if isinstance(raw, str):
                    data = json.loads(raw)
                else:
                    data = raw
            else:
                with urllib.request.urlopen(request, timeout=timeout) as resp:
                    raw = resp.read(MAX_MODELS_BYTES + 1)
                if len(raw) > MAX_MODELS_BYTES:
                    raise SettingsError("models response too large")
                data = json.loads(raw.decode("utf-8", "replace"))
        except SettingsError:
            raise
        except Exception as exc:
            message = redact(f"{type(exc).__name__}: {exc}", extra=(api_key,))
            raise SettingsError(f"could not fetch models: {message}") from exc
        models = _extract_model_entries(data)
        if not models:
            fallback = list(OPENCODE_GO_FALLBACK_MODELS) \
                if base.rstrip("/") == OPENCODE_GO_BASE_URL.rstrip("/") else []
            if fallback:
                _log_settings("models_fetch", {
                    "endpoint": endpoint,
                    "status": "empty_fallback",
                    "count": len(fallback),
                    "fallback": True,
                    "has_api_key": bool(api_key),
                    "has_auth_header": bool(api_key),
                    "transport": "injected" if transport is not None else "urllib",
                    "duration_ms": round(
                        (time.monotonic() - started) * 1000.0, 3),
                }, level=logging.INFO)
                return fallback
            raise SettingsError("models response contained no model IDs")
        _log_settings("models_fetch", {
            "endpoint": endpoint,
            "status": "ok",
            "count": len(models),
            "fallback": False,
            "has_api_key": bool(api_key),
            "has_auth_header": bool(api_key),
            "transport": "injected" if transport is not None else "urllib",
            "duration_ms": round((time.monotonic() - started) * 1000.0, 3),
        }, level=logging.INFO)
        return models
    except Exception as exc:
        _log_settings("models_fetch", {
            "endpoint": endpoint,
            "status": "error",
            "count": 0,
            "fallback": False,
            "has_api_key": bool(api_key),
            "has_auth_header": bool(api_key),
            "transport": "injected" if transport is not None else "urllib",
            "duration_ms": round((time.monotonic() - started) * 1000.0, 3),
            "error": redact(f"{type(exc).__name__}: {exc}", extra=(api_key,)),
        }, level=logging.WARNING)
        raise


def models_with_fallback(base_url: str, api_key: str = "", *,
                         timeout: float = MODELS_TIMEOUT_S,
                         transport=None) -> dict[str, Any]:
    """Return fetched model IDs or the static catalog with a safe error."""
    try:
        models = fetch_models(base_url, api_key, timeout=timeout,
                              transport=transport)
        return {"models": models, "fallback": False, "error": None}
    except SettingsError as exc:
        fallback = list(OPENCODE_GO_FALLBACK_MODELS)
        return {"models": fallback, "fallback": True,
                "error": redact(str(exc), extra=(api_key,))}


def dexter_connection_status(url: str, *, timeout: float = 0.6) -> dict[str, Any]:
    """Best-effort local Dexter endpoint check (explicit user action only)."""
    from .server_lifecycle import model_status, port_ready

    try:
        cleaned = _validate_ws_url(str(url or ""))
    except SettingsError as exc:
        _log_settings("dexter_test", {
            "url": _safe_log_endpoint(url or ""),
            "ok": False,
            "reachable": False,
            "status": "validation_error",
            "error": _logging_utils.redact(str(exc)),
        }, level=logging.WARNING)
        return {"ok": False, "reachable": False, "error": str(exc),
                "modelStatus": None, "modelKind": ""}
    if not cleaned:
        cleaned = str(DEFAULT_SETTINGS["dexter_url"])
    reachable = False
    error_text = None
    try:
        reachable = bool(port_ready(cleaned, timeout=timeout))
    except Exception as exc:
        reachable = False
        error_text = _logging_utils.redact(f"{type(exc).__name__}: {exc}")
    text, kind = model_status()
    _log_settings("dexter_test", {
        "url": _safe_log_endpoint(cleaned),
        "ok": True,
        "reachable": bool(reachable),
        "status": "reachable" if reachable else "not_reachable",
        "error": error_text,
        "model_status": text,
        "model_kind": kind,
    }, level=logging.INFO if reachable else logging.DEBUG)
    return {
        "ok": True,
        "reachable": reachable,
        "status": ("Dexter server reachable" if reachable
                   else "Dexter server not reachable"),
        "url": cleaned,
        "modelStatus": text,
        "modelKind": kind,
    }
