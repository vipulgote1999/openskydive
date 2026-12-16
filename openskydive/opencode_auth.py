"""Read-only reuse of the local OpenCode CLI login for OpenCode Go.

OpenCode stores credentials in a SQLite database under the user's data
directory (``~/.local/share/opencode/opencode.db``).  This module reads the
database strictly read-only, after conservative file-permission/symlink
checks, and returns a token only in memory.  It never logs, prints, copies or
persists the token, and never refreshes or modifies the database.

Preference order: an active unexpired OAuth token for integration ``opencode``
(which works against the OpenCode Go gateway), then the static ``opencode-go``
key row as a fallback only when no valid OAuth token exists (the static key
can be expired upstream).  Set ``OPENSKYDIVE_NO_OPENCODE_AUTH=1`` to disable
all access.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import time
import urllib.parse
from pathlib import Path

from . import logging_utils as _logging_utils

__all__ = ["load_opencode_go_key", "opencode_db_path"]

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MAX_TOKEN_LEN = 8192
_EXPIRY_SKEW_S = 60.0
_AUTH_LOG_DEDUPE_S = 30.0
_LAST_AUTH_LOG: tuple[tuple, float] | None = None


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_path(value) -> str:
    try:
        return _logging_utils.redact(str(value))
    except Exception:
        return "<path>"


def _log_auth(event: str, data: dict, *, level: int = logging.DEBUG) -> None:
    """Emit one deduplicated auth-loader event (never tokens or DB rows)."""
    global _LAST_AUTH_LOG
    if not _logging_active():
        return
    try:
        now = time.monotonic()
        sig = (event, json.dumps(data, sort_keys=True, default=str))
        last = _LAST_AUTH_LOG
        if last is not None and last[0] == sig and (now - last[1]) < _AUTH_LOG_DEDUPE_S:
            return
        _LAST_AUTH_LOG = (sig, now)
        _logging_utils.log_event(
            "config", event, data, level=level, component="opencode_auth")
    except Exception:
        pass


def _reject_reason(path: Path) -> str:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "stat_error"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return "not_regular"
    if st.st_uid != os.getuid():
        return "owner_mismatch"
    if (st.st_mode & 0o077) != 0:
        return "insecure_permissions"
    return "rejected"


def opencode_db_path(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


def _opt_out() -> bool:
    return (os.environ.get("OPENSKYDIVE_NO_OPENCODE_AUTH", "")
            .strip().lower() in _TRUTHY)


def _safe_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid != os.getuid():
        return False
    if (st.st_mode & 0o077) != 0:
        return False
    return True


def _valid_token(value) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or len(token) > _MAX_TOKEN_LEN:
        return None
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        return None
    return token


def _expires_at(raw, now: float) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value <= 0:
        return None
    # Epoch milliseconds when clearly larger than seconds-since-1970.
    if value > 1e12:
        value /= 1000.0
    return value


def _parse_oauth(value) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    try:
        data = json.loads(value)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("type") != "oauth":
        return None
    token = _valid_token(data.get("access"))
    if not token:
        return None
    return token, "opencode-auth:opencode.oauth"


def _parse_static_key(value) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    try:
        data = json.loads(value)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("type") != "key":
        return None
    token = _valid_token(data.get("key"))
    if not token:
        return None
    return token, "opencode-auth:opencode-go.key"


def load_opencode_go_key(path: Path | str | None = None, *,
                         now: float | None = None) -> tuple[str, str] | None:
    """Return ``(token, source)`` from the local OpenCode store, or None.

    Strictly read-only and side-effect free.  Never raises; all failures
    degrade to None so callers can fall back to env/saved keys or mock.
    """
    if _opt_out():
        _log_auth("opt_out", {"reason": "OPENSKYDIVE_NO_OPENCODE_AUTH"})
        return None
    db_path = opencode_db_path(path)
    _log_auth("loader_start", {"path": _safe_path(db_path)})
    if not _safe_file(db_path):
        _log_auth("path_rejected", {
            "path": _safe_path(db_path),
            "reason": _reject_reason(db_path),
        })
        return None
    current = time.time() if now is None else float(now)
    quoted = urllib.parse.quote(str(db_path), safe="/:")
    uri = f"file:{quoted}?mode=ro"
    conn = None
    rows = []
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA query_only = ON")
        except Exception:
            pass
        cur = conn.execute(
            "SELECT integration_id, value FROM credential "
            "WHERE active = 1 AND integration_id IN ('opencode', 'opencode-go')"
        )
        rows = list(cur.fetchall())
    except Exception as exc:
        _log_auth("loader_error", {
            "path": _safe_path(db_path),
            "error_type": type(exc).__name__,
        })
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    oauth_candidates: list[tuple[str, str]] = []
    key_candidates: list[tuple[str, str]] = []
    expired_sources: set[str] = set()
    for integration_id, raw_value in rows:
        if isinstance(raw_value, bytes):
            try:
                raw_value = raw_value.decode("utf-8", errors="strict")
            except Exception:
                continue
        if integration_id == "opencode":
            parsed = _parse_oauth(raw_value)
            if parsed is None:
                continue
            try:
                data = json.loads(raw_value)
            except Exception:
                continue
            expires = _expires_at(data.get("expires"), current)
            if expires is None:
                continue
            if expires + _EXPIRY_SKEW_S < current:
                expired_sources.add("opencode-auth:opencode.oauth")
                continue
            oauth_candidates.append(parsed)
        elif integration_id == "opencode-go":
            parsed = _parse_static_key(raw_value)
            if parsed is not None:
                key_candidates.append(parsed)
    for source in sorted(expired_sources):
        _log_auth("credential_expired", {
            "path": _safe_path(db_path),
            "source": source,
            "skew_s": _EXPIRY_SKEW_S,
        })
    if oauth_candidates:
        token, source = oauth_candidates[0]
        try:
            _logging_utils.remember_secret(token)
        except Exception:
            pass
        _log_auth("credential_selected", {
            "path": _safe_path(db_path),
            "source": source,
            "fallback": False,
        }, level=logging.INFO)
        return token, source
    if key_candidates:
        token, source = key_candidates[0]
        try:
            _logging_utils.remember_secret(token)
        except Exception:
            pass
        _log_auth("credential_selected", {
            "path": _safe_path(db_path),
            "source": source,
            "fallback": True,
        }, level=logging.INFO)
        return token, source
    _log_auth("credential_unavailable", {
        "path": _safe_path(db_path),
        "reason": "no_usable_credential",
        "expired": bool(expired_sources),
    })
    return None
