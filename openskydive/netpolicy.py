"""URL/network policy for local providers and websocket transports.

Local model backends (Dexter, d1-Omni, Ollaya) are loopback-only: their
endpoint URL must use an explicit allowed scheme, include a host, carry no
userinfo/credentials, have a valid TCP port when specified, and resolve
exclusively to loopback addresses (``127.0.0.0/8`` or ``::1``).  This is the
defence-in-depth counterpart to the Ghidra Freefall finding about
websocket transport credentials: an endpoint cannot silently point at a
remote host or smuggle credentials in the authority before any socket is
opened.

Errors are fixed, generic :class:`URLPolicyError` messages (a
``ValueError`` subclass).  They never echo the raw URL, host credentials,
query tokens, or fragments, so a rejected URL cannot leak secrets through
logs or UI notices.
"""
from __future__ import annotations

import ipaddress
import socket
import threading
from urllib.parse import SplitResult, urlsplit

from . import logging_utils as _logging

__all__ = [
    "URLPolicyError",
    "validate_loopback_url",
    "validate_local_provider_url",
    "validate_realtime_ws_url",
]


class URLPolicyError(ValueError):
    """Raised when a provider URL violates the local/transport policy.

    The message is always a fixed, generic reason: raw URL text (and thus
    any credentials/query tokens) is intentionally never included.
    """


_VALIDATION_LOG_LOCK = threading.Lock()
_VALIDATION_LOG_STATE = None
_VALIDATION_LOG_SEEN: set[tuple] = set()


def _should_log_validation(key: tuple) -> bool:
    """Suppress repeated identical success probes in the same logging state.

    Lifecycle/poller probes can validate the same local URL several times a
    second; logging every identical result flooded DEBUG events without
    adding information. Rejected URLs remain always logged.
    """
    global _VALIDATION_LOG_STATE
    try:
        state = _logging.get_logging_state()
    except Exception:
        state = None
    if state is None:
        return True
    with _VALIDATION_LOG_LOCK:
        if state is not _VALIDATION_LOG_STATE:
            _VALIDATION_LOG_STATE = state
            _VALIDATION_LOG_SEEN.clear()
        if key in _VALIDATION_LOG_SEEN:
            return False
        if len(_VALIDATION_LOG_SEEN) >= 256:
            _VALIDATION_LOG_SEEN.clear()
        _VALIDATION_LOG_SEEN.add(key)
        return True


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("netpolicy", event, data or {}, level=level)
    except Exception:
        pass


def _safe_scheme(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 32:
        return None
    if not value[0].isascii() or not value[0].isalpha():
        return None
    for ch in value:
        if not ch.isascii() or not (ch.isalnum() or ch in "+-."):
            return None
    return value.lower()


def _safe_url_metadata(url: object, allowed_schemes: object = None) -> dict:
    """Metadata safe to log about a (possibly rejected) URL.

    Never includes the raw URL, userinfo, path, query or fragment.  The
    hostname is optional and passes through credential redaction; any
    password/token/query material is represented only by boolean flags.
    """
    data: dict = {"url_type": type(url).__name__}
    if allowed_schemes is not None:
        try:
            values = (
                (allowed_schemes,)
                if isinstance(allowed_schemes, str)
                else tuple(allowed_schemes))
            data["allowed_schemes"] = [
                s if _safe_scheme(s) is not None else "[invalid]"
                for s in values
            ]
        except Exception:
            pass
    if not isinstance(url, str):
        return data
    data["url_chars"] = len(url)
    if "?" in url:
        data["has_query"] = True
    if "#" in url:
        data["has_fragment"] = True
    try:
        parsed = urlsplit(url)
    except Exception:
        data["parsed"] = False
        return data
    data["parsed"] = True
    scheme = _safe_scheme(parsed.scheme or "")
    if scheme is not None:
        data["scheme"] = scheme
    else:
        data["scheme"] = "[invalid]" if parsed.scheme else None
    try:
        data["has_userinfo"] = bool(
            "@" in parsed.netloc
            or parsed.username is not None
            or parsed.password is not None)
    except Exception:
        data["has_userinfo"] = None
    try:
        host = parsed.hostname
    except Exception:
        host = None
        data["host"] = None
        data["host_valid"] = False
    else:
        if host:
            try:
                host_text = str(host)
                redacted = _logging.redact(host_text)
                if len(redacted) > 255:
                    redacted = redacted[:252] + "..."
                data["host"] = redacted
                if redacted != host_text:
                    data["host_redacted"] = True
            except Exception:
                data["host"] = "[unavailable]"
        else:
            data["host"] = None
    try:
        port = parsed.port
        data["port"] = port if isinstance(port, int) else None
        data["port_valid"] = True
    except Exception:
        data["port"] = None
        data["port_valid"] = False
    return data


def _log_rejection(
    operation: str,
    exc: URLPolicyError,
    url: object,
    *,
    allowed_schemes: object = None,
    resolved_loopback: bool | None = None,
    **extra: object,
) -> None:
    try:
        data = _safe_url_metadata(url, allowed_schemes)
        data.update({
            "operation": operation,
            "reason": str(exc),
            "error_type": type(exc).__name__,
            "resolved_loopback": resolved_loopback,
        })
        data.update(extra)
        _log("url_rejected", data, level="WARNING")
    except Exception:
        pass


def _log_validation_success(
    operation: str,
    parsed: SplitResult,
    *,
    allowed_schemes: object = None,
    resolved_loopback: bool | None = None,
) -> None:
    try:
        host = parsed.hostname
        host_text = None
        if host:
            host_text = _logging.redact(str(host))
            if len(host_text) > 255:
                host_text = host_text[:252] + "..."
        try:
            port = parsed.port
        except Exception:
            port = None
        data = {
            "operation": operation,
            "scheme": _safe_scheme(parsed.scheme or ""),
            "host": host_text,
            "port": port,
            "resolved_loopback": resolved_loopback,
        }
        if allowed_schemes is not None:
            try:
                if isinstance(allowed_schemes, str):
                    data["allowed_schemes"] = [allowed_schemes]
                else:
                    data["allowed_schemes"] = list(allowed_schemes)
            except Exception:
                pass
        key = (
            data.get("operation"), data.get("scheme"), data.get("host"),
            data.get("port"), data.get("resolved_loopback"),
            tuple(data.get("allowed_schemes") or ()),
        )
        if _should_log_validation(key):
            _log("url_validated", data, level="DEBUG")
    except Exception:
        pass


def _all_loopback_addresses(host: str, port: int | None) -> bool:
    """Resolve *host* and return True only when every address is loopback.

    Resolution failures raise a fixed ``URLPolicyError``.  A hostname that
    resolves to a mix of loopback and non-loopback addresses is rejected
    (returns False); callers treat that as non-loopback.
    """
    try:
        infos = socket.getaddrinfo(host, port)
    except (OSError, UnicodeError, ValueError) as exc:
        raise URLPolicyError(
            "URL host could not be resolved for loopback policy"
        ) from exc
    if not infos:
        raise URLPolicyError(
            "URL host could not be resolved for loopback policy"
        )
    for info in infos:
        try:
            sockaddr = info[4]
            raw_addr = sockaddr[0]
            if isinstance(raw_addr, bytes):
                raw_addr = raw_addr.decode("ascii", errors="strict")
            addr_text = str(raw_addr).split("%", 1)[0]
            address = ipaddress.ip_address(addr_text)
        except Exception as exc:
            raise URLPolicyError(
                "URL host could not be resolved for loopback policy"
            ) from exc
        if address.is_loopback:
            continue
        mapped = getattr(address, "ipv4_mapped", None)
        if mapped is not None and mapped.is_loopback:
            continue
        return False
    return True


def _parse_and_validate(
    url: object,
    allowed_schemes: tuple[str, ...],
    reject_userinfo: bool,
) -> SplitResult:
    if not isinstance(url, str) or not url:
        raise URLPolicyError("URL must be a non-empty string")
    if any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
        for ch in url
    ):
        raise URLPolicyError("URL contains invalid characters")
    try:
        parsed = urlsplit(url)
    except (ValueError, UnicodeError) as exc:
        raise URLPolicyError("URL is malformed") from exc

    if isinstance(allowed_schemes, str):
        allowed_schemes = (allowed_schemes,)
    schemes = tuple(str(s).lower() for s in allowed_schemes)
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        raise URLPolicyError("URL must include an explicit allowed scheme")
    if scheme not in schemes:
        allowed = ", ".join(schemes) if schemes else "(none)"
        raise URLPolicyError(f"URL scheme is not allowed; expected one of: {allowed}")

    host = parsed.hostname
    if not host:
        raise URLPolicyError("URL must include a host")
    if any(ch in host for ch in "/\\?#@") or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host
    ):
        raise URLPolicyError("URL host is malformed")

    if reject_userinfo:
        if (
            "@" in parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise URLPolicyError("URL must not include credentials/userinfo")

    try:
        port = parsed.port
    except (ValueError, TypeError) as exc:
        raise URLPolicyError("URL port is invalid") from exc
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if netloc.endswith(":") and port is None:
        raise URLPolicyError("URL port is invalid")
    if port is not None and not (1 <= port <= 65535):
        raise URLPolicyError(
            "URL port must be a number between 1 and 65535"
        )
    return parsed


def _validate_loopback_impl(
    url: str,
    allowed_schemes: tuple[str, ...],
    require_loopback: bool,
    reject_userinfo: bool,
    operation: str,
) -> SplitResult:
    try:
        parsed = _parse_and_validate(url, allowed_schemes, reject_userinfo)
    except URLPolicyError as exc:
        _log_rejection(operation, exc, url,
                       allowed_schemes=allowed_schemes)
        raise
    resolved_loopback = None
    if require_loopback:
        host = parsed.hostname or ""
        try:
            resolved_loopback = _all_loopback_addresses(host, parsed.port)
        except URLPolicyError as exc:
            _log_rejection(operation, exc, url,
                           allowed_schemes=allowed_schemes,
                           resolved_loopback=None)
            raise
        if not resolved_loopback:
            exc = URLPolicyError("URL host must be a loopback address")
            _log_rejection(operation, exc, url,
                           allowed_schemes=allowed_schemes,
                           resolved_loopback=False)
            raise exc
    _log_validation_success(operation, parsed,
                            allowed_schemes=allowed_schemes,
                            resolved_loopback=resolved_loopback)
    return parsed


def validate_loopback_url(
    url: str,
    allowed_schemes: tuple[str, ...] = ("ws",),
    require_loopback: bool = True,
    reject_userinfo: bool = True,
) -> SplitResult:
    """Validate *url* for a local/loopback transport and return its parts.

    The URL must use an explicit scheme from *allowed_schemes*, have a
    non-empty host, reject userinfo credentials (unless *reject_userinfo*
    is False), and have a valid port if present.  When *require_loopback*
    is true, every address *host* resolves to must be loopback
    (``127.0.0.0/8`` or ``::1``); ``localhost`` and literal loopback IPs
    are still resolved and checked.  Failures raise
    :class:`URLPolicyError` with a fixed, redacted message.
    """
    return _validate_loopback_impl(
        url, allowed_schemes, require_loopback, reject_userinfo,
        "loopback_url")


def validate_local_provider_url(
    url: str,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> SplitResult:
    """Validate a local provider endpoint (loopback-only, no userinfo).

    Local providers have no remote opt-in: credentials/userinfo are always
    rejected and the host must resolve only to loopback addresses.
    """
    return _validate_loopback_impl(
        url, allowed_schemes, True, True, "local_provider_url")


def validate_realtime_ws_url(url: str) -> SplitResult:
    """Validate a Realtime/cloud websocket URL (dual loopback policy).

    - Userinfo credentials are always rejected.
    - ``ws://`` is accepted only for loopback hosts (all resolved addresses
      loopback), e.g. a local dev server.
    - ``wss://`` is required for non-loopback/cloud hosts.  A confirmed
      all-loopback host must use ``ws://`` rather than ``wss://``.
    """
    try:
        parsed = _parse_and_validate(url, ("ws", "wss"), reject_userinfo=True)
    except URLPolicyError as exc:
        _log_rejection("realtime_ws_url", exc, url,
                       allowed_schemes=("ws", "wss"))
        raise
    host = parsed.hostname or ""
    scheme = parsed.scheme.lower()
    if scheme == "ws":
        try:
            resolved_loopback = _all_loopback_addresses(host, parsed.port)
        except URLPolicyError as exc:
            _log_rejection("realtime_ws_url", exc, url,
                           allowed_schemes=("ws", "wss"),
                           resolved_loopback=None)
            raise
        if not resolved_loopback:
            exc = URLPolicyError(
                "non-loopback websocket URL must use wss://"
            )
            _log_rejection("realtime_ws_url", exc, url,
                           allowed_schemes=("ws", "wss"),
                           resolved_loopback=False)
            raise exc
        _log_validation_success(
            "realtime_ws_url", parsed,
            allowed_schemes=("ws", "wss"), resolved_loopback=True)
        return parsed
    # wss:// is valid for remote cloud hosts.  Reject it only when the host
    # is confirmed to resolve exclusively to loopback addresses.  If local
    # resolution is unavailable we cannot classify it as loopback, and the
    # TLS transport itself is still secure; allow the connection attempt.
    resolved_loopback = None
    try:
        resolved_loopback = _all_loopback_addresses(host, parsed.port)
    except URLPolicyError:
        resolved_loopback = None
    if resolved_loopback:
        exc = URLPolicyError(
            "loopback websocket URL must use ws://"
        )
        _log_rejection("realtime_ws_url", exc, url,
                       allowed_schemes=("ws", "wss"),
                       resolved_loopback=True)
        raise exc
    _log_validation_success(
        "realtime_ws_url", parsed,
        allowed_schemes=("ws", "wss"), resolved_loopback=resolved_loopback)
    return parsed
