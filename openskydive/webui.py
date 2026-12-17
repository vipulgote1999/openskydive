"""Local web control surface for OpenSkydive (--gui).

A stdlib-only HTTP/SSE server serves the compiled React UI from
``openskydive/webui/static`` and exposes the live session over a small
JSON API:

  GET  /api/snapshot          current state + conversation turns
  GET  /api/events            SSE stream (snapshot, event, turn_finished,
                              state, shutdown)
  POST /api/run               {instruction} start a new turn
  POST /api/steer             {text} queue a mid-task steer
  POST /api/stop              stop the active instruction
  POST /api/speed             {value} cursor speed (0.1..10)
  POST /api/quit              close the server/browser window

The browser is launched in a chromeless app window with its own
temporary profile; closing that window exits the GUI.  No third-party
Python dependencies are needed at runtime.
"""
from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

from . import logging_utils as _logging_utils
from .frames import BackendUnavailable
from .gui import (
    _log_result, _result_summary, parse_speed, provider_is_mock,
    result_completion_failed,
)
from .redact import redact
from .safety import ConfirmationDecision, ConfirmationRequest
from . import settings as settings_store

try:
    from .gui_voice import (
        GuiVoiceListener, start_listen_shortcut, voice_status,
    )
except Exception:  # pragma: no cover - defensive import fallback
    GuiVoiceListener = None
    start_listen_shortcut = None
    voice_status = None

# Prefer importing these names so tests can patch either module attribute.
resolve_provider = settings_store.resolve_provider

STATIC_DIR = Path(__file__).resolve().parent / "webui" / "static"
MAX_BODY = 64 * 1024
_EVENT_SKIP = {"instruction", "input_mode", "perceived"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
# The state poller runs every 200 ms; cache expensive read-only status
# discovery while keeping live session fields (running/listening/level)
# dynamic on every poll.
_STATUS_CACHE_TTL = 2.0
_MODEL_STATUS_CACHE_TTL = 3.0
_SPEECH_OUTPUT_CACHE_TTL = 5.0
_SETTINGS_CACHE_TTL = 2.0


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


def _safe_log_text_extra(value, secret: str = "") -> str:
    try:
        extra = (secret,) if isinstance(secret, str) and len(secret) >= 8 else ()
        return _logging_utils.redact(str(value), extra)
    except Exception:
        return "<unprintable>"


def _safe_log_endpoint(url, *secrets) -> str:
    try:
        text = str(url)
    except Exception:
        return "<unprintable>"
    try:
        text = re.sub(r"(?i)(://)[^/@?#]*@", r"\1[redacted]@", text)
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


def _text_fields(text, key: str = "text") -> dict:
    try:
        length = len(text or "")
    except Exception:
        length = 0
    fields = {f"{key}_chars": length}
    if _bodies_enabled():
        fields[key] = text
    return fields


def _log_webui(event: str, data: dict | None = None, *,
               level: int = logging.INFO, type_: str = "webui") -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            type_, event, data or {}, level=level, component="webui")
    except Exception:
        pass


def _log_webui_exception(event: str, exc: BaseException,
                         **fields) -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_exception(
            "webui", exc, event=event, **fields)
    except Exception:
        pass


def _settings_payload_log(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    out: dict = {}
    for raw_key, value in payload.items():
        key = str(raw_key)
        low = key.lower()
        if low in ("api_key", "apikey"):
            if isinstance(value, str):
                out[key] = {
                    "provided": bool(value.strip()),
                    "masked": "••••••••" if value.strip() else "",
                }
            else:
                out[key] = {"provided": False, "masked": ""}
        elif isinstance(value, str):
            if "url" in low:
                out[key] = _safe_log_endpoint(value)
            else:
                out[key] = _safe_log_text(value)
        elif isinstance(value, (bool, int, float)) or value is None:
            out[key] = value
        else:
            out[key] = _safe_log_text(value)
    return out


def _settings_key_source(settings: dict | None, secret: str) -> str:
    if not secret:
        return "none"
    try:
        stored = str((settings or {}).get("api_key") or "").strip()
    except Exception:
        stored = ""
    if stored:
        return "saved"
    env_key = (os.environ.get("OPENCODE_API_KEY")
               or os.environ.get("OPENAI_API_KEY") or "").strip()
    if env_key and env_key == secret:
        return "env"
    return "opencode-auth"


def _require_str_field(data: dict, key: str) -> str:
    """Fetch a required non-empty string field without coercing other types."""
    value = data.get(key)
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _event_dict(ev) -> dict:
    # Session Event.ts is time.monotonic(); the browser needs wall-clock
    # seconds, and the event has just been emitted, so stamp receipt time.
    if isinstance(ev, dict):
        data = dict(ev)
        if not data.get("ts") or float(data.get("ts", 0)) < 1_000_000_000:
            data["ts"] = time.time()
        return data
    return {
        "kind": str(getattr(ev, "kind", "")),
        "text": str(getattr(ev, "text", "")),
        "action": str(getattr(ev, "action", "")),
        "args": getattr(ev, "args", None),
        "ts": time.time(),
    }


class _SettingsBusyError(ValueError):
    """Raised when settings cannot be changed while a task is running."""


def _component_label(component) -> str:
    if component is None:
        return "off"
    try:
        backend = getattr(component, "backend", None)
        if isinstance(backend, str) and backend.strip():
            return backend.strip()
        name = getattr(component, "name", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
        return type(component).__name__
    except Exception:
        return "unknown"


def _safe_attr(obj, name, default=None):
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _provider_models(provider) -> list[str]:
    """Collect real model identifiers from a provider (and its children)."""
    models: list[str] = []
    seen_providers: set[int] = set()

    def add(value) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in models:
                models.append(text)

    def walk(p, depth: int = 0) -> None:
        if p is None or depth > 6 or id(p) in seen_providers:
            return
        seen_providers.add(id(p))
        name = str(_safe_attr(p, "name", "") or "")
        child_llm = _safe_attr(p, "llm", None)
        child_realtime = _safe_attr(p, "realtime", None)
        children = _safe_attr(p, "providers", None) or []
        has_children = (child_llm is not None or child_realtime is not None
                        or bool(children))
        if not has_children:
            model = _safe_attr(p, "model", None)
            server_model = _safe_attr(p, "server_model", None)
            if name == "mock":
                add("offline mock")
            elif isinstance(model, str) and model.strip():
                add(model)
            elif (isinstance(server_model, str) and server_model.strip()
                  and server_model.strip().lower() != "unknown"):
                add(server_model)
            elif name == "dexter":
                add("Dexter-1")
            elif name == "realtime-audio":
                add(_safe_attr(p, "model", None)
                    or os.environ.get("OPENAI_REALTIME_MODEL")
                    or "realtime-audio")
            elif name == "d1-omni":
                add("D1-Omni")
        if child_llm is not None:
            walk(child_llm, depth + 1)
        if child_realtime is not None:
            walk(child_realtime, depth + 1)
        for sub in children:
            walk(sub, depth + 1)

    try:
        walk(provider)
    except Exception:
        pass
    return models


def _provider_is_mock(provider) -> bool:
    name = str(_safe_attr(provider, "name", "") or "").lower()
    if name == "mock":
        return True
    if name in ("planned-hybrid", "hybrid", "fallback"):
        models = _provider_models(provider)
        return not any(m != "offline mock" and m != "MockProvider"
                       for m in models)
    return False


def _session_has_api_key(session) -> bool:
    provider = _safe_attr(session, "provider", None)
    seen: set[int] = set()

    def walk(p, depth: int = 0) -> bool:
        if p is None or depth > 6 or id(p) in seen:
            return False
        seen.add(id(p))
        key = _safe_attr(p, "api_key", None)
        if isinstance(key, str) and key.strip():
            return True
        for attr in ("llm", "realtime"):
            if walk(_safe_attr(p, attr, None), depth + 1):
                return True
        for sub in _safe_attr(p, "providers", None) or []:
            if walk(sub, depth + 1):
                return True
        return False

    try:
        if walk(provider):
            return True
    except Exception:
        pass
    try:
        saved = settings_store.load_settings()
        key, _source = settings_store.resolve_api_key_with_source(saved)
        if key:
            return True
    except Exception:
        pass
    return False


class WebUiController:
    """Thread-safe run controller + live event hub behind the web UI.

    Mirrors GuiController's submit/stop/speed semantics and adds live
    event capture (via AgentSession.event_listener), a turn log, and
    Server-Sent-Event fan-out for browser clients."""

    def __init__(self, session):
        self.session = session
        self._lock = threading.RLock()
        self._subs: set[queue.Queue] = set()
        self.turns: list[dict] = []
        self.running = False
        self.last_result = None
        self._turn_seq = 0
        self._active_turn_id: str | None = None
        self._turn_stopped = False
        self._closed = False
        self.speed = 1.0
        try:
            cfg_speed = getattr(getattr(session, "config", None),
                                "cursor_speed", None)
            if cfg_speed is not None:
                self.speed = float(cfg_speed)
        except (TypeError, ValueError):
            self.speed = 1.0
        self._last_state_sig = None
        self._poller: threading.Thread | None = None
        self._stop_poller = threading.Event()
        self._run_threads: list[threading.Thread] = []
        self.listen_mode = "off"
        self.global_shortcut = "off"
        self.global_shortcut_reason: str | None = None
        self.voice_listener = None
        self._settings_lock = threading.RLock()
        self._voice_status_cache: tuple[float, dict] | None = None
        self._speech_output_cache: tuple[float, str] | None = None
        self._model_status_cache: tuple[float, tuple] | None = None
        self._settings_cache: tuple[tuple, float, dict] | None = None
        # Lock order: _confirm_lock before _lock whenever both are held.
        self._confirm_lock = threading.Lock()
        self._confirm_event = threading.Event()
        self._pending_confirm: dict | None = None
        self._confirm_decision: bool | None = None
        self._confirm_resolution_reason = ""
        self._confirm_resolution_source = ""
        self._confirm_local = threading.local()
        self._install_listener()
        self._install_listening_listener()
        self._install_confirmer()
        _log_webui("controller_init", {
            "session_type": type(session).__name__ if session is not None else None,
            "speed": self.speed,
            "listen_mode": self.listen_mode,
        }, level=logging.DEBUG)

    def _install_listening_listener(self) -> None:
        """Bridge session-level listening changes into a live state push.

        The global Ctrl+Space watcher calls session.start_listening() /
        stop_listening() directly, bypassing controller.set_listening;
        this observer keeps SSE clients and restored pages immediately in
        sync instead of waiting for the next poll."""
        prev = getattr(self.session, "listening_listener", None)

        def _listener(active=True, level=None):
            if callable(prev):
                try:
                    prev(active, level)
                except TypeError:
                    try:
                        prev(active)
                    except Exception:
                        pass
                except Exception:
                    pass
            self.notify_listening_changed()

        try:
            self.session.listening_listener = _listener
        except Exception:
            pass

    def notify_listening_changed(self) -> None:
        """Broadcast the current listening/session state immediately."""
        with self._lock:
            if self._closed:
                return
            state = self._state_locked()
        self._broadcast({"type": "state", "state": state})

    def _install_confirmer(self) -> None:
        """Route risky-action approvals to the browser card when the
        session was built for the web UI (confirm_via_ui)."""
        cfg = getattr(self.session, "config", None)
        if not getattr(cfg, "confirm_via_ui", False):
            return
        guard = getattr(self.session, "guard", None)
        if guard is None or not hasattr(guard, "confirmer"):
            return
        self._prev_confirmer = getattr(guard, "confirmer", None)
        guard.confirmer = self._ask_confirmation

    @staticmethod
    def _sanitize_timeout(raw) -> float:
        if raw is None:
            return 30.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 30.0
        if not math.isfinite(value):
            return 30.0
        if value < 0:
            return 0.0
        return value

    def _confirm_timeout_seconds(self) -> float:
        """Configured approval timeout, sanitized (explicit 0 allowed)."""
        raw = getattr(getattr(self.session, "config", None),
                      "confirm_timeout_s", 30.0)
        return self._sanitize_timeout(raw)

    def _deny_pending_locked(self, reason: str = "approval denied",
                             source: str = "stop") -> bool:
        """Permanently deny and clear any pending approval (lock held)."""
        pending = self._pending_confirm
        if pending is None:
            return False
        confirm_id = pending.get("id") or pending.get("confirm_id")
        self._pending_confirm = None
        self._confirm_decision = False
        self._confirm_resolution_reason = reason
        self._confirm_resolution_source = source
        self._confirm_event.set()
        outcome = ("stopped" if source == "stop"
                   else "closed" if source == "close" else "denied")
        _log_webui("confirm_deny", {
            "confirm_id": confirm_id,
            "approved": False,
            "reason": _safe_log_text(reason),
            "source": source,
            "timed_out": False,
            "outcome": outcome,
            "status": "denied",
        }, level=logging.INFO)
        return True

    def _new_confirm_id(self) -> str:
        return f"confirm-{secrets.token_urlsafe(18)}"

    def _ask_confirmation(self, request) -> ConfirmationDecision:
        """Blocking confirmer called from the session worker thread; asks
        the browser over SSE and waits for /api/confirm (auto-deny on
        timeout). Never performs the action itself."""
        timeout = self._confirm_timeout_seconds()
        incoming = request if isinstance(request, ConfirmationRequest) else None
        if incoming is not None:
            if incoming.timeout_s is not None:
                timeout = self._sanitize_timeout(incoming.timeout_s)
            req_id = incoming.confirm_id or self._new_confirm_id()
            action_text = incoming.action or "risky action"
            kind = incoming.kind
            req_source = incoming.source or "webui"
            req_reason = incoming.reason or (
                "This action is risky and needs your approval before it runs.")
        else:
            req_id = self._new_confirm_id()
            action_text = (request.describe()
                           if hasattr(request, "describe") else str(request))
            kind = str(getattr(request, "kind", "") or "")
            req_source = "webui"
            req_reason = ("This action is risky and needs your approval "
                          "before it runs.")
        self._confirm_local.last_timeout_action = None
        with self._confirm_lock:
            with self._lock:
                closed_before = self._closed
                stopped_before = self._closed or self._turn_stopped
            if stopped_before:
                source = "close" if closed_before else "stop"
                reason = f"approval denied by {source}"
                _log_webui("confirm_resolve", {
                    "confirm_id": req_id,
                    "approved": False,
                    "reason": reason,
                    "source": source,
                    "timed_out": False,
                    "outcome": "closed" if source == "close" else "stopped",
                    "status": "denied",
                    "pending_created": False,
                }, level=logging.INFO)
                return ConfirmationDecision(
                    approved=False,
                    reason=reason,
                    source=source,
                    timed_out=False,
                    confirm_id=req_id,
                )
            req = {
                "id": req_id,
                "confirm_id": req_id,
                "action": action_text,
                "kind": kind,
                "reason": req_reason,
                "source": req_source,
                "timeout_s": timeout,
                "timeoutSeconds": timeout,
                "requestedAt": time.time(),
            }
            self._pending_confirm = req
            self._confirm_decision = None
            self._confirm_resolution_reason = ""
            self._confirm_resolution_source = ""
            self._confirm_event.clear()
            # Broadcast while holding _confirm_lock so no confirm/stop can
            # resolve the request before the card has been announced.
            self._broadcast({"type": "confirm_request", "request": dict(req)})
        _log_webui("confirm_request", {
            "confirm_id": req_id,
            "kind": kind,
            "reason": _safe_log_text(req_reason),
            "source": req_source,
            "timeout_s": timeout,
            "approved": None,
            "timed_out": False,
            **_text_fields(action_text, key="action"),
        }, level=logging.INFO)
        got = self._confirm_event.wait(timeout)
        timed_out = not got
        with self._confirm_lock:
            # A stop/close resolves pending to False under this lock and
            # clears it; only the single resolution accepted by confirm()
            # or stop() can set the decision.  Re-check stop/close here so
            # an approval accepted just before stop cannot run after it.
            if timed_out:
                approved = False
                res_reason = "approval timed out"
                res_source = "timeout"
            else:
                approved = bool(self._confirm_decision) if got else False
                res_reason = self._confirm_resolution_reason
                res_source = self._confirm_resolution_source
                with self._lock:
                    if self._closed or self._turn_stopped:
                        approved = False
                        if res_source not in ("stop", "close"):
                            res_source = "close" if self._closed else "stop"
                            res_reason = f"approval denied by {res_source}"
                if not approved and not res_reason:
                    res_reason = "confirmation denied"
                if not res_source:
                    res_source = "webui"
            if self._pending_confirm is not None and \
                    self._pending_confirm.get("id") == req_id:
                self._pending_confirm = None
            self._confirm_decision = None
            self._confirm_resolution_reason = ""
            self._confirm_resolution_source = ""
            self._confirm_event.clear()
            if timed_out:
                self._confirm_local.last_timeout_action = action_text
            decision = ConfirmationDecision(
                approved=bool(approved),
                reason=res_reason,
                source=res_source,
                timed_out=timed_out,
                confirm_id=req_id,
            )
            # Broadcast under the lock for the same ordering guarantee as
            # confirm_request: a follow-up request cannot overtake this one.
            self._broadcast({
                "type": "confirm_resolved",
                "requestId": req_id,
                "confirm_id": req_id,
                "approved": bool(approved),
                "reason": res_reason,
                "source": res_source,
                "timedOut": timed_out,
                "timed_out": timed_out,
            })
        if timed_out:
            outcome = "timeout"
        elif approved:
            outcome = "approved"
        elif res_source == "stop":
            outcome = "stopped"
        elif res_source == "close":
            outcome = "closed"
        else:
            outcome = "denied"
        _log_webui("confirm_resolve", {
            "confirm_id": req_id,
            "approved": bool(approved),
            "reason": _safe_log_text(res_reason),
            "source": res_source,
            "timed_out": bool(timed_out),
            "outcome": outcome,
            "status": ("approved" if approved else
                       "timeout" if timed_out else "denied"),
        }, level=logging.INFO)
        if timed_out:
            _log_webui("confirm_timeout", {
                "confirm_id": req_id,
                "reason": _safe_log_text(res_reason),
                "source": res_source,
                "timed_out": True,
                "approved": False,
            }, level=logging.INFO)
        return decision

    def confirm(self, request_id: str, approve: bool):
        """Resolve a pending approval card request. Returns (ok, error)."""
        if not isinstance(request_id, str) or not request_id:
            _log_webui("confirm_error", {
                "ok": False,
                "reason": "invalid_request_id",
                "error": "Approval request id is required",
                "approved": approve if type(approve) is bool else None,
            }, level=logging.WARNING)
            return False, "Approval request id is required"
        if type(approve) is not bool:
            _log_webui("confirm_error", {
                "ok": False,
                "reason": "invalid_decision",
                "error": "Approval decision must be a boolean",
                "confirm_id": request_id,
                "approved": None,
            }, level=logging.WARNING)
            return False, "Approval decision must be a boolean"
        with self._confirm_lock:
            pending = self._pending_confirm
            if pending is None:
                _log_webui("confirm_error", {
                    "ok": False,
                    "reason": "no_pending",
                    "error": "No approval is pending",
                    "confirm_id": request_id,
                    "approved": bool(approve),
                }, level=logging.WARNING)
                return False, "No approval is pending"
            if request_id != pending.get("id"):
                _log_webui("confirm_error", {
                    "ok": False,
                    "reason": "id_mismatch",
                    "error": "Approval request id does not match",
                    "confirm_id": request_id,
                    "pending_confirm_id": pending.get("id"),
                    "approved": bool(approve),
                }, level=logging.WARNING)
                return False, "Approval request id does not match"
            with self._lock:
                closed = self._closed
                stopped = self._turn_stopped
            if closed or stopped:
                source = "close" if closed else "stop"
                self._deny_pending_locked(
                    reason=f"approval denied by {source}", source=source)
                error = ("Controller is closed" if closed
                         else "Controller is stopped")
                _log_webui("confirm_error", {
                    "ok": False,
                    "reason": "closed" if closed else "stopped",
                    "error": error,
                    "confirm_id": request_id,
                    "approved": bool(approve),
                    "source": source,
                }, level=logging.WARNING)
                return False, error
            self._confirm_decision = approve
            self._confirm_resolution_reason = (
                "approved by user" if approve else "denied by user")
            self._confirm_resolution_source = "webui"
            self._pending_confirm = None
            self._confirm_event.set()
        _log_webui("confirm_approve" if approve else "confirm_deny", {
            "ok": True,
            "confirm_id": request_id,
            "approved": bool(approve),
            "source": "webui",
            "reason": ("approved by user" if approve else "denied by user"),
            "timed_out": False,
            "status": "approved" if approve else "denied",
        }, level=logging.INFO)
        return True, ""

    # -- session event bridge ------------------------------------------
    def _install_listener(self) -> None:
        prev = getattr(self.session, "event_listener", None)

        def _listener(ev):
            if callable(prev):
                try:
                    prev(ev)
                except Exception:
                    pass
            self._on_session_event(ev)

        try:
            self.session.event_listener = _listener
        except Exception:
            pass

    def _on_session_event(self, ev) -> None:
        evd = _event_dict(ev)
        if evd.get("kind") in _EVENT_SKIP:
            return
        if evd.get("kind") == "denied-risky":
            timed_out_action = getattr(
                self._confirm_local, "last_timeout_action", None)
            if timed_out_action is not None:
                self._confirm_local.last_timeout_action = None
                if evd.get("action") == timed_out_action or not evd.get("action"):
                    text = str(evd.get("text") or "")
                    lower = text.lower()
                    if "timed out" not in lower and "timeout" not in lower:
                        evd["text"] = (text + " — approval timed out").strip(" —")
        with self._lock:
            turn = None
            if self._active_turn_id is not None:
                turn = next((t for t in self.turns
                             if t["id"] == self._active_turn_id), None)
            payload = {"type": "event", "event": evd,
                       "turnId": turn["id"] if turn else None}
            if turn is not None and turn["status"] == "running":
                turn["events"].append(evd)
        self._broadcast(payload)

    # -- subscriptions --------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=512)
        with self._lock:
            self._subs.add(q)
            count = len(self._subs)
        _log_webui("sse_connect", {
            "subscribers": count,
            "queue_id": id(q),
        }, level=logging.DEBUG)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)
            count = len(self._subs)
        _log_webui("sse_disconnect", {
            "subscribers": count,
            "queue_id": id(q),
        }, level=logging.DEBUG)

    def _broadcast(self, payload: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

    # -- state / snapshot ----------------------------------------------
    def _invalidate_status_caches(self, *, settings: bool = False) -> None:
        self._voice_status_cache = None
        self._speech_output_cache = None
        self._model_status_cache = None
        if settings:
            self._settings_cache = None

    def _model_status(self):
        now = time.monotonic()
        cache = self._model_status_cache
        if cache is not None and now < cache[0]:
            return cache[1]
        try:
            from . import server_lifecycle as _sl
            result = _sl.model_status()
        except Exception:
            result = (None, "")
        self._model_status_cache = (now + _MODEL_STATUS_CACHE_TTL, result)
        return result

    def _load_settings_cached(self) -> dict:
        try:
            path = settings_store.config_path()
        except Exception:
            path = None
        if path is not None:
            try:
                st = path.stat()
                sig: tuple = (
                    str(path), st.st_ino, st.st_mtime_ns, st.st_ctime_ns,
                    st.st_size)
            except OSError:
                sig = (str(path), None, None, None, None)
        else:
            sig = ("", None, None)
        now = time.monotonic()
        cache = self._settings_cache
        if cache is not None and cache[0] == sig and now < cache[1]:
            return cache[2]
        try:
            settings = settings_store.load_settings()
        except Exception:
            settings = dict(settings_store.DEFAULT_SETTINGS)
        self._settings_cache = (
            sig, now + _SETTINGS_CACHE_TTL, settings)
        return settings

    def _voice_input_state(self, persistent: bool) -> dict:
        now = time.monotonic()
        cache = self._voice_status_cache
        if cache is not None and now < cache[0]:
            status = cache[1]
        else:
            if voice_status is None:
                status = {
                    "available": False, "backend": "unavailable",
                    "mode": "auto", "label": "Voice unavailable",
                    "recorder": None,
                }
            else:
                try:
                    listener = self.voice_listener
                    stt = _safe_attr(listener, "_stt", None)
                    status = voice_status(stt)
                except Exception:
                    status = {
                        "available": False, "backend": "unavailable",
                        "mode": "auto", "label": "Voice unavailable",
                        "recorder": None,
                    }
            self._voice_status_cache = (
                now + _STATUS_CACHE_TTL, status)
        listener_state = _safe_attr(self.voice_listener, "stt_state", None)
        if not status.get("available"):
            stt_state = "unavailable"
        elif listener_state in ("transcribing", "error"):
            stt_state = listener_state
        elif persistent:
            stt_state = "listening"
        elif listener_state == "unavailable":
            stt_state = "unavailable"
        else:
            stt_state = "idle"
        return {
            "speechInput": str(status.get("label") or "Voice unavailable"),
            "speechInputAvailable": bool(status.get("available")),
            "sttBackend": str(status.get("backend") or "unavailable"),
            "sttMode": str(status.get("mode") or "auto"),
            "sttState": stt_state,
            "sttRecorder": status.get("recorder"),
        }

    def _speech_output_label(self) -> str:
        now = time.monotonic()
        cache = self._speech_output_cache
        if cache is not None and now < cache[0]:
            return cache[1]
        try:
            from .voice import resolve_speech_output
            _out, notice = resolve_speech_output()
            label = str(notice)
        except Exception:
            label = "speech output unavailable"
        self._speech_output_cache = (
            now + _SPEECH_OUTPUT_CACHE_TTL, label)
        return label

    def _state_locked(self) -> dict:
        session = self.session
        provider_obj = _safe_attr(session, "provider", None)
        provider = _safe_attr(_safe_attr(session, "config", None), "provider", None)
        provider_name = (_safe_attr(provider_obj, "name", None)
                         or _safe_attr(provider, "name", None) or "mock")
        backend_name = getattr(getattr(session, "input_backend", None),
                               "name", None) or "synthetic"
        persistent = bool(getattr(session, "listening_active", False))
        level = getattr(session, "listening_level", None)
        listening = persistent or level is not None
        lifecycle_text, lifecycle_kind = self._model_status()
        models = _provider_models(provider_obj)
        is_mock = _provider_is_mock(provider_obj)
        model_display = None
        if models:
            if is_mock and all(m == "offline mock" for m in models):
                model_display = "Offline mock (no model)"
            else:
                model_display = " + ".join(models)
        elif is_mock:
            model_display = "Offline mock (no model)"
        config = _safe_attr(session, "config", None)
        saved_settings = self._load_settings_cached()
        allow_mock = bool(getattr(session, "allow_mock", False)
                          or getattr(session, "mock_explicit", False))
        env_allow = os.environ.get("OPENSKYDIVE_ALLOW_MOCK", "").strip().lower()
        if env_allow in ("1", "true", "on", "yes"):
            allow_mock = True
        if saved_settings.get("allow_mock"):
            allow_mock = True
        try:
            mock_blocked = bool(is_mock and not allow_mock)
        except Exception:
            mock_blocked = False
        voice = self._voice_input_state(persistent)
        usage = None
        usage_fn = getattr(session, "usage_report", None)
        if callable(usage_fn):
            try:
                usage = usage_fn()
            except Exception:
                usage = None
        return {
            "running": bool(self.running),
            "sessionState": getattr(session, "state", None),
            "mode": str(getattr(config, "mode", None) or "drive"),
            "listening": bool(listening),
            "listeningActive": persistent,
            "listeningLevel": None if level is None else float(level),
            "listenMode": str(self.listen_mode or "off"),
            "globalShortcut": str(self.global_shortcut or "off"),
            "globalShortcutAvailable": self.global_shortcut == "active",
            "globalShortcutReason": self.global_shortcut_reason,
            "speed": round(float(self.speed), 2),
            "provider": str(provider_name),
            "backend": str(backend_name),
            "model": model_display,
            "modelStatus": lifecycle_text,
            "modelKind": lifecycle_kind,
            "isMock": bool(is_mock),
            "mockBlocked": mock_blocked,
            "allowMock": bool(allow_mock),
            "hasApiKey": bool(_session_has_api_key(session)),
            "verifier": _component_label(
                _safe_attr(config, "verifier", None)),
            "decider": _component_label(
                _safe_attr(config, "decider", None)),
            "speechInput": voice["speechInput"],
            "speechInputAvailable": voice["speechInputAvailable"],
            "sttBackend": voice["sttBackend"],
            "sttMode": voice["sttMode"],
            "sttState": voice["sttState"],
            "sttRecorder": voice["sttRecorder"],
            "speechOutput": self._speech_output_label(),
            "stream": bool(saved_settings.get("stream", True)),
            "streamPreferred": bool(saved_settings.get("stream", True)),
            "reasoningEffort": str(saved_settings.get("reasoning_effort")
                                     or "none"),
            "usage": usage,
            "now": time.time(),
        }

    def state(self) -> dict:
        with self._lock:
            return self._state_locked()

    def _snapshot_locked(self) -> dict:
        # Caller must hold _confirm_lock and _lock (lock order: confirm
        # lock first) so _pending_confirm is read on its owning lock.
        return {
            "turns": copy.deepcopy(self.turns),
            "state": self._state_locked(),
            "pendingConfirm": copy.deepcopy(getattr(self, "_pending_confirm", None)),
            "now": time.time(),
        }

    def snapshot(self) -> dict:
        with self._confirm_lock:
            with self._lock:
                return self._snapshot_locked()

    # -- actions --------------------------------------------------------
    def submit(self, instruction, input_mode: str = "text"):
        """Start a run. Returns (ok, error_message)."""
        if not isinstance(instruction, str):
            _log_webui("submit", {
                "ok": False,
                "reason": "invalid_type",
                "error": "Instruction must be a non-empty string",
                "input_mode": input_mode,
            }, level=logging.INFO)
            return False, "Instruction must be a non-empty string"
        text = instruction.strip()
        if not text:
            _log_webui("submit", {
                "ok": False,
                "reason": "empty",
                "error": "Instruction is empty",
                "input_mode": input_mode,
                "instruction_chars": 0,
            }, level=logging.INFO)
            return False, "Instruction is empty"
        from .gui import MOCK_BLOCKED_ERROR, session_mock_blocked
        if session_mock_blocked(self.session):
            _log_webui("submit", {
                "ok": False,
                "reason": "mock_blocked",
                "mock_blocked": True,
                "error": MOCK_BLOCKED_ERROR,
                "input_mode": input_mode,
                **_text_fields(text, key="instruction"),
            }, level=logging.WARNING)
            return False, MOCK_BLOCKED_ERROR
        error = None
        turn_id = None
        with self._confirm_lock:
            with self._lock:
                if self._closed:
                    error = "Controller is closed"
                elif self.running:
                    error = "A task is already running"
                else:
                    self._turn_seq += 1
                    turn_id = f"t{self._turn_seq}"
                    turn = {
                        "id": turn_id,
                        "instruction": text,
                        "inputMode": input_mode,
                        "status": "running",
                        "startedAt": time.time(),
                        "finishedAt": None,
                        "events": [],
                        "summary": None,
                        "executed": [],
                        "wouldExecute": [],
                        "blocked": [],
                        "denied": [],
                        "stoppedBy": None,
                    }
                    self.turns.append(turn)
                    self.running = True
                    self._turn_stopped = False
                    self._active_turn_id = turn_id
                    snap = self._snapshot_locked()
                    self._run_threads = [
                        t for t in self._run_threads if t.is_alive()]
                    worker = threading.Thread(
                        target=self._execute, args=(text, input_mode, turn_id),
                        daemon=True, name="openskydive-webui-run")
                    self._run_threads.append(worker)
                    # Announce turn_started before the worker can emit events;
                    # _lock is held (and re-entrant for _broadcast), so the
                    # worker's first event broadcast cannot overtake it.
                    self._broadcast({
                        "type": "turn_started", "turnId": turn_id,
                        "turn": copy.deepcopy(turn), "snapshot": snap,
                    })
                    worker.start()
        if error is not None:
            _log_webui("submit", {
                "ok": False,
                "reason": "closed" if error == "Controller is closed"
                else "running",
                "error": error,
                "input_mode": input_mode,
                **_text_fields(text, key="instruction"),
            }, level=logging.INFO)
            return False, error
        _log_webui("submit", {
            "ok": True,
            "reason": None,
            "error": "",
            "turn_id": turn_id,
            "input_mode": input_mode,
            "status": "started",
            **_text_fields(text, key="instruction"),
        }, level=logging.INFO)
        return True, ""

    def _run_instruction(self, text: str, mode: str):
        """Call session.run_instruction, supporting legacy one-arg sessions
        by signature inspection (never by catching/replaying TypeError)."""
        fn = self.session.run_instruction
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return fn(text, input_mode=mode)
        accepts_input_mode = False
        positional_only_input_mode = False
        for p in sig.parameters.values():
            if p.kind is inspect.Parameter.VAR_KEYWORD:
                accepts_input_mode = True
                break
            if p.name == "input_mode":
                if p.kind is inspect.Parameter.POSITIONAL_ONLY:
                    positional_only_input_mode = True
                elif p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                inspect.Parameter.KEYWORD_ONLY):
                    accepts_input_mode = True
        if accepts_input_mode:
            return fn(text, input_mode=mode)
        if positional_only_input_mode:
            return fn(text, mode)
        return fn(text)

    def _execute(self, text: str, mode: str, turn_id: str) -> None:
        started = time.perf_counter()
        _log_webui("turn_started", {
            "turn_id": turn_id,
            "input_mode": mode,
            **_text_fields(text, key="instruction"),
        }, level=logging.INFO)
        try:
            result = self._run_instruction(text, mode)
        except Exception as exc:  # surfaced in UI, never crashes the server
            result = f"error: {exc}"
            _log_webui_exception("worker_exception", exc, turn_id=turn_id,
                                 input_mode=mode)
        is_mock = _provider_is_mock(_safe_attr(self.session, "provider", None))
        # Log before publishing running=False / turn completion, and skip
        # logging entirely once close() has begun: close() joins this
        # thread, so no stdout write can outlive close()/shutdown.
        with self._lock:
            still_open = not self._closed
        if still_open:
            try:
                _log_result(text, result)
            except Exception:
                pass
        try:
            with self._confirm_lock:
                with self._lock:
                    turn = next((t for t in self.turns
                                 if t["id"] == turn_id), None)
                    self.running = False
                    self.last_result = result
                    if turn is not None:
                        if isinstance(result, str):
                            turn["status"] = "error"
                            turn["summary"] = result[:200]
                            turn["error"] = result
                        else:
                            stopped = getattr(result, "stopped_by", None)
                            failed = result_completion_failed(result)
                            # Any non-None stopped_by — including
                            # "unverified", a normal terminal SessionResult
                            # verdict — is reported as a stopped (not
                            # error) turn; status "error" is reserved for
                            # raised exceptions / string results.
                            if stopped:
                                turn["status"] = "stopped"
                            elif failed or is_mock:
                                turn["status"] = "blocked"
                            else:
                                turn["status"] = "done"
                            turn["stoppedBy"] = stopped
                            turn["demo"] = bool(is_mock)
                            result_events = getattr(result, "events", None) or []
                            turn["verified"] = getattr(result, "verified", None)
                            reason = getattr(result, "verification_reason", None)
                            turn["verificationReason"] = (
                                str(reason) if reason else None)
                            turn["verificationError"] = any(
                                (ev.get("kind") if isinstance(ev, dict)
                                 else getattr(ev, "kind", "")) == "verify-error"
                                for ev in result_events)
                            turn["summary"] = _result_summary(
                                result, demo_mock=bool(is_mock))
                            turn["executed"] = list(
                                getattr(result, "executed", []) or [])
                            turn["wouldExecute"] = list(
                                getattr(result, "would_execute", []) or [])
                            turn["blocked"] = list(
                                getattr(result, "blocked", []) or [])
                            turn["denied"] = list(
                                getattr(result, "denied", []) or [])
                        turn["finishedAt"] = time.time()
                    finished = copy.deepcopy(turn) if turn is not None else None
                    snap = self._snapshot_locked()
            if _logging_active():
                try:
                    bodies = _bodies_enabled()
                    summary = (finished or {}).get("summary")
                    verified = (None if isinstance(result, str)
                                else getattr(result, "verified", None))
                    verification_reason = (
                        None if isinstance(result, str)
                        else getattr(result, "verification_reason", None))
                    error_text = (result if isinstance(result, str) else None)
                    log_data = {
                        "turn_id": turn_id,
                        "input_mode": mode,
                        "status": (finished or {}).get("status"),
                        "stoppedBy": (finished or {}).get("stoppedBy"),
                        "stopped_by": (finished or {}).get("stoppedBy"),
                        "verified": verified,
                        "verification_reason": (
                            _safe_log_text(verification_reason)
                            if verification_reason is not None else None),
                        "demo": bool((finished or {}).get("demo", is_mock)),
                        "result_type": type(result).__name__,
                        "executed_count": len(
                            (finished or {}).get("executed") or []),
                        "denied_count": len(
                            (finished or {}).get("denied") or []),
                        "blocked_count": len(
                            (finished or {}).get("blocked") or []),
                        "would_execute_count": len(
                            (finished or {}).get("wouldExecute") or []),
                        "summary_chars": len(summary or ""),
                        "event_count": len(
                            (finished or {}).get("events") or []),
                        "duration_ms": round(
                            (time.perf_counter() - started) * 1000.0, 3),
                        "instruction_chars": len(text or ""),
                    }
                    if bodies:
                        log_data["summary"] = summary
                        log_data["instruction"] = text
                        log_data["executed"] = list(
                            (finished or {}).get("executed") or [])
                        log_data["denied"] = list(
                            (finished or {}).get("denied") or [])
                        log_data["blocked"] = list(
                            (finished or {}).get("blocked") or [])
                        log_data["would_execute"] = list(
                            (finished or {}).get("wouldExecute") or [])
                        if error_text is not None:
                            log_data["error"] = _safe_log_text(error_text)
                    elif error_text is not None:
                        log_data["error"] = _safe_log_text(error_text)
                    _log_webui("turn_finished", log_data,
                               level=(logging.ERROR
                                      if log_data["status"] == "error"
                                      else logging.INFO))
                except Exception:
                    pass
            self._broadcast({"type": "turn_finished", "turnId": turn_id,
                             "turn": finished, "snapshot": snap})
        finally:
            with self._lock:
                try:
                    self._run_threads.remove(threading.current_thread())
                except ValueError:
                    pass

    # -- listening / settings / models ---------------------------------
    def set_listening(self, enabled: bool | None = None) -> bool:
        """Toggle or set persistent listening on the session safely."""
        session = self.session
        with self._lock:
            current = bool(getattr(session, "listening_active", False))
        target = (not current) if enabled is None else bool(enabled)
        listen_error = None
        try:
            if target:
                start = getattr(session, "start_listening", None)
                if callable(start):
                    start()
                else:
                    session.listening_active = True
                    setter = getattr(session, "_set_listening", None)
                    if callable(setter):
                        setter(0.0)
                    else:
                        session.listening_level = 0.0
            else:
                stop = getattr(session, "stop_listening", None)
                if callable(stop):
                    stop()
                else:
                    session.listening_active = False
                    setter = getattr(session, "_set_listening", None)
                    if callable(setter):
                        setter(None)
                    else:
                        session.listening_level = None
        except Exception as exc:
            # Never crash the server on a session-like object that rejects
            # the transition; report the resulting state honestly.
            listen_error = _safe_log_text(f"{type(exc).__name__}: {exc}")
        self._invalidate_status_caches()
        state = self.state()
        active = bool(state.get("listeningActive"))
        _log_webui("listen", {
            "requested": enabled,
            "target": target,
            "current_before": current,
            "active": active,
            "listening_active": active,
            "status": "ok" if listen_error is None else "error",
            "error": listen_error,
            "stt_backend": state.get("sttBackend"),
            "stt_mode": state.get("sttMode"),
            "stt_state": state.get("sttState"),
        }, level=logging.INFO)
        self._broadcast({"type": "state", "state": state})
        return active

    def set_global_shortcut(self, status: str,
                            reason: str | None = None) -> None:
        self.global_shortcut = status if status in (
            "active", "unavailable", "off") else "unavailable"
        self.global_shortcut_reason = reason
        _log_webui("global_shortcut", {
            "status": self.global_shortcut,
            "reason": _safe_log_text(reason) if reason else None,
        }, level=logging.DEBUG)
        self._broadcast({"type": "state", "state": self.state()})

    def get_settings(self) -> dict:
        return settings_store.safe_settings(settings_store.load_settings())

    def update_settings(self, payload: dict) -> dict:
        stage = "validate"
        secret = ""
        merged = None
        try:
            with self._settings_lock:
                session = self.session
                with self._lock:
                    is_running = bool(self.running or
                                      _safe_attr(session, "state", None) == "running")
                if is_running:
                    raise _SettingsBusyError(
                        "Cannot change settings while a task is running")
                current = settings_store.load_settings()
                stage = "validate"
                merged = settings_store.validate_update(payload, current=current)
                stage = "apply"
                secret = settings_store.resolve_api_key(merged)
                try:
                    built = settings_store.build_components(merged)
                except Exception as exc:
                    detail = redact(str(exc), extra=(secret,))
                    raise ValueError(
                        f"Could not apply settings: {detail}") from exc
                requested_backend = None
                if isinstance(payload, dict) and isinstance(
                        payload.get("backend"), str):
                    requested_backend = payload.get("backend").strip().lower()
                allow_mock = bool(
                    merged.get("allow_mock")
                    or requested_backend == "mock"
                    or current.get("allow_mock"))
                with self._confirm_lock:
                    with self._lock:
                        if self._closed:
                            raise ValueError("Controller is closed")
                        if self.running or _safe_attr(
                                session, "state", None) == "running":
                            raise _SettingsBusyError(
                                "Cannot change settings while a task is running")
                        settings_store.apply_to_session(
                            session, merged, built)
                        try:
                            session.allow_mock = bool(
                                provider_is_mock(built["provider"])
                                and allow_mock)
                        except Exception:
                            pass
                        cfg = _safe_attr(session, "config", None)
                        if cfg is not None:
                            try:
                                cfg.allow_mock = allow_mock
                            except Exception:
                                pass
                key_source = _settings_key_source(merged, secret)
                _log_webui("settings_apply", {
                    "status": "ok",
                    "stage": "apply",
                    "payload_keys": (sorted(payload)
                                     if isinstance(payload, dict) else []),
                    "payload_fields": _settings_payload_log(payload),
                    "has_api_key": bool(secret),
                    "key_source": key_source,
                    **settings_store._settings_log_fields(merged),
                }, level=logging.INFO)
                stage = "save"
                try:
                    saved = settings_store.save_settings(merged)
                except Exception as exc:
                    detail = redact(str(exc), extra=(secret,))
                    raise ValueError(
                        f"Could not save settings: {detail}") from exc
                _log_webui("settings_save", {
                    "status": "ok",
                    "stage": "save",
                    "has_api_key": bool(secret),
                    "key_source": key_source,
                    **settings_store._settings_log_fields(saved),
                }, level=logging.INFO)
                self._invalidate_status_caches(settings=True)
                state = self.state()
                self._broadcast({"type": "state", "state": state})
                return settings_store.safe_settings(saved)
        except Exception as exc:
            error_text = _safe_log_text_extra(
                f"{type(exc).__name__}: {exc}", secret)
            _log_webui("settings_update_error", {
                "status": "error",
                "stage": stage,
                "error": error_text,
                "payload_keys": (sorted(payload)
                                 if isinstance(payload, dict) else []),
                "payload_fields": _settings_payload_log(payload),
                "has_api_key": bool(secret),
                "key_source": (_settings_key_source(merged, secret)
                               if isinstance(merged, dict) else "none"),
            }, level=logging.WARNING)
            raise

    def fetch_models(self, payload: dict) -> dict:
        base = ""
        preset = ""
        supplied_key = ""
        key_source = "none"
        try:
            if not isinstance(payload, dict):
                raise ValueError("expected a JSON object")
            allowed = {"base_url", "baseUrl", "api_key", "apiKey", "preset",
                       "provider_preset"}
            for key in payload:
                if key not in allowed:
                    raise ValueError(f"unknown field: {key!r}")
            for key in ("base_url", "baseUrl", "api_key", "apiKey", "preset",
                        "provider_preset"):
                if key in payload and not isinstance(payload.get(key), str):
                    raise ValueError(f"{key} must be a string")
            saved = settings_store.load_settings()
            base = str(payload.get("base_url", payload.get("baseUrl", ""))
                       or "").strip()
            preset = str(payload.get("preset", payload.get(
                "provider_preset", saved.get("provider_preset", ""))) or "").strip()
            if not base:
                base = str(saved.get("base_url") or "").strip()
            if not base and preset == settings_store.OPENCODE_GO_PRESET:
                base = settings_store.OPENCODE_GO_BASE_URL
            if not base:
                base = settings_store.OPENCODE_GO_BASE_URL
            supplied_key = str(payload.get("api_key", payload.get("apiKey", ""))
                               or "").strip()
            key = supplied_key or settings_store.resolve_api_key(
                saved, prefer_env=False)
            key_source = ("supplied" if supplied_key
                          else _settings_key_source(saved, key))
            try:
                result = settings_store.models_with_fallback(base, key)
            except Exception as exc:
                detail = redact(str(exc), extra=(key,))
                fallback = list(settings_store.OPENCODE_GO_FALLBACK_MODELS)
                _log_webui("models_fetch", {
                    "status": "error",
                    "base_url": _safe_log_endpoint(base, key),
                    "preset": preset,
                    "count": len(fallback),
                    "fallback": True,
                    "error": _safe_log_text_extra(
                        f"{type(exc).__name__}: {exc}", key) or detail,
                    "has_api_key": bool(key),
                    "key_source": key_source,
                    "supplied_key": bool(supplied_key),
                }, level=logging.WARNING)
                return {
                    "models": fallback,
                    "fallback": True,
                    "error": detail,
                }
            models = list(result.get("models", []))
            _log_webui("models_fetch", {
                "status": "fallback" if result.get("fallback") else "ok",
                "base_url": _safe_log_endpoint(base, key),
                "preset": preset,
                "count": len(models),
                "fallback": bool(result.get("fallback", False)),
                "error": (_safe_log_text_extra(result.get("error"), key)
                          if result.get("error") else None),
                "has_api_key": bool(key),
                "key_source": key_source,
                "supplied_key": bool(supplied_key),
            }, level=logging.WARNING if result.get("fallback")
                else logging.INFO)
            return result
        except Exception as exc:
            _log_webui("models_fetch", {
                "status": "error",
                "base_url": _safe_log_endpoint(base, supplied_key),
                "preset": preset,
                "count": 0,
                "fallback": False,
                "error": _safe_log_text_extra(
                    f"{type(exc).__name__}: {exc}", supplied_key),
                "has_api_key": bool(supplied_key),
                "key_source": key_source,
                "supplied_key": bool(supplied_key),
                "stage": "validation",
            }, level=logging.WARNING)
            raise

    def stop(self) -> None:
        # Unblock a worker waiting on an approval card: stopping always
        # permanently denies the pending risky action and rejects any
        # late/concurrent confirm().
        with self._confirm_lock:
            with self._lock:
                was_running = bool(self.running)
                if self.running:
                    self._turn_stopped = True
            denied_pending = self._deny_pending_locked(
                reason="approval denied by stop", source="stop")
        stop_error = None
        try:
            self.session.stop()
        except Exception as exc:
            stop_error = _safe_log_text(f"{type(exc).__name__}: {exc}")
        self._broadcast({"type": "state", "state": self.state()})
        _log_webui("stop", {
            "status": "error" if stop_error else "ok",
            "error": stop_error,
            "was_running": was_running,
            "denied_pending": bool(denied_pending),
            "source": "controller",
        }, level=logging.INFO)

    def steer(self, text):
        """Queue mid-task steering. Returns (ok, error_message)."""
        if not isinstance(text, str):
            _log_webui("steer", {
                "ok": False,
                "reason": "invalid_type",
                "error": "Steer text must be a non-empty string",
                "status": "rejected",
            }, level=logging.INFO)
            return False, "Steer text must be a non-empty string"
        text = text.strip()
        if not text:
            _log_webui("steer", {
                "ok": False,
                "reason": "empty",
                "error": "Steer text is empty",
                "status": "rejected",
                "text_chars": 0,
            }, level=logging.INFO)
            return False, "Steer text is empty"
        if not self.running:
            _log_webui("steer", {
                "ok": False,
                "reason": "not_running",
                "error": "No task is running",
                "status": "rejected",
                **_text_fields(text),
            }, level=logging.INFO)
            return False, "No task is running"
        fn = getattr(self.session, "queue_steer", None)
        if not callable(fn):
            _log_webui("steer", {
                "ok": False,
                "reason": "unsupported",
                "error": "This session does not support steering",
                "status": "rejected",
                **_text_fields(text),
            }, level=logging.INFO)
            return False, "This session does not support steering"
        try:
            fn(text)
        except Exception as exc:
            _log_webui("steer", {
                "ok": False,
                "reason": "error",
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "status": "error",
                **_text_fields(text),
            }, level=logging.WARNING)
            return False, str(exc)
        _log_webui("steer", {
            "ok": True,
            "reason": None,
            "error": "",
            "status": "queued",
            **_text_fields(text),
        }, level=logging.INFO)
        return True, ""

    def set_speed(self, value) -> float:
        try:
            speed = parse_speed(value)
        except Exception as exc:
            _log_webui("speed", {
                "ok": False,
                "reason": "invalid",
                "value": _safe_log_text(value),
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "status": "rejected",
            }, level=logging.WARNING)
            raise
        try:
            self.session.set_cursor_speed(speed)
        except Exception as exc:
            _log_webui("speed", {
                "ok": False,
                "reason": "error",
                "speed": speed,
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "status": "error",
            }, level=logging.WARNING)
            raise
        with self._lock:
            self.speed = speed
        _log_webui("speed", {
            "ok": True,
            "speed": speed,
            "status": "ok",
        }, level=logging.INFO)
        self._broadcast({"type": "state", "state": self.state()})
        return speed

    def set_mode(self, mode: str) -> str:
        """Switch control mode while idle: drive | dry-run | guide.

        Checking ``running`` and applying the mode change happen atomically
        under the controller lock so submit() cannot start a turn midway."""
        try:
            with self._lock:
                if self.running:
                    raise ValueError(
                        "Cannot change mode while a task is running")
                setter = getattr(self.session, "set_mode", None)
                if callable(setter):
                    mode = setter(mode)
                else:
                    if mode not in ("drive", "dry-run", "guide"):
                        raise ValueError(
                            f"unknown mode: {mode!r} "
                            "(expected drive, dry-run or guide)")
                    cfg = getattr(self.session, "config", None)
                    if cfg is None:
                        raise ValueError("session has no configuration")
                    cfg.mode = mode
        except Exception as exc:
            _log_webui("mode", {
                "ok": False,
                "mode": _safe_log_text(mode),
                "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                "status": "error",
            }, level=logging.WARNING)
            raise
        _log_webui("mode", {
            "ok": True,
            "mode": mode,
            "status": "ok",
        }, level=logging.INFO)
        self._broadcast({"type": "state", "state": self.state()})
        return mode

    # -- state polling ---------------------------------------------------
    def start_poller(self) -> None:
        if self._poller is not None and self._poller.is_alive():
            return
        self._stop_poller.clear()
        self._poller = threading.Thread(target=self._poll_loop, daemon=True,
                                        name="openskydive-webui-state")
        self._poller.start()

    def _poll_loop(self) -> None:
        while not self._stop_poller.wait(0.2):
            if self._closed:
                return
            try:
                state = self.state()
                level = state.get("listeningLevel")
                sig = (state.get("running"), state.get("sessionState"),
                       state.get("listening"), state.get("listeningActive"),
                       None if level is None else round(float(level), 2),
                       state.get("listenMode"), state.get("globalShortcut"),
                       state.get("globalShortcutReason"),
                       state.get("speed"), state.get("provider"),
                       state.get("backend"), state.get("model"),
                       state.get("modelStatus"), state.get("modelKind"),
                       state.get("isMock"), state.get("mockBlocked"),
                       state.get("hasApiKey"), state.get("verifier"),
                       state.get("decider"), state.get("speechInput"),
                       state.get("speechInputAvailable"),
                       state.get("sttBackend"), state.get("sttState"),
                       state.get("speechOutput"), state.get("stream"),
                       state.get("streamPreferred"),
                       state.get("reasoningEffort"))
                if sig != self._last_state_sig:
                    self._last_state_sig = sig
                    self._broadcast({"type": "state", "state": state})
            except Exception:
                pass

    def close(self) -> None:
        with self._confirm_lock:
            with self._lock:
                self._closed = True
                self._stop_poller.set()
                poller = self._poller
                threads = list(self._run_threads)
            denied_pending = self._deny_pending_locked(
                reason="approval denied by close", source="close")
        if (poller is not None and poller.is_alive()
                and poller is not threading.current_thread()):
            poller.join(timeout=1.0)
        # Bounded join of run workers, including any that just finished
        # logging; no worker may keep writing to stdout after close().
        deadline = time.monotonic() + 2.0
        for thread in threads:
            if thread is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if thread.is_alive():
                thread.join(timeout=remaining)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(None)
            except Exception:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except Exception:
                    pass
        _log_webui("close", {
            "status": "ok",
            "denied_pending": bool(denied_pending),
            "workers": len(threads),
            "subscribers": len(subs),
        }, level=logging.DEBUG)


def _make_handler(owner: "WebUiServer"):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "OpenSkydiveWebUI/1.0"

        def log_message(self, fmt, *args):  # keep stdout clean
            pass

        def send_response(self, code, message=None):  # type: ignore[override]
            try:
                self._osk_status = int(code)
            except Exception:
                pass
            return super().send_response(code, message)

        def _dispatch(self, method: str, handler):
            started = time.perf_counter()
            self._osk_status = None
            raw_path = getattr(self, "path", "") or ""
            path = urlparse(raw_path).path
            try:
                return handler()
            except Exception as exc:
                _log_webui_exception("http_handler_error", exc,
                                     method=method, path=path)
                raise
            finally:
                duration_ms = (time.perf_counter() - started) * 1000.0
                is_api = path.startswith("/api/")
                status = getattr(self, "_osk_status", None)
                _log_webui("request", {
                    "method": method,
                    "path": path,
                    "status": status,
                    "duration_ms": round(duration_ms, 3),
                    "api": is_api,
                    "sse": path == "/api/events",
                }, level=logging.INFO if is_api else logging.DEBUG,
                    type_="http")

        def _send_json(self, status: int, obj: dict) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            try:
                raw_path = getattr(self, "path", "") or ""
                path = urlparse(raw_path).path
                if path.startswith("/api/"):
                    _log_webui("api_error", {
                        "method": getattr(self, "command", None),
                        "path": path,
                        "status": int(status),
                        "error": _safe_log_text(message),
                    }, level=(logging.WARNING if int(status) >= 500
                              else logging.INFO))
                else:
                    _log_webui("static_error", {
                        "method": getattr(self, "command", None),
                        "path": path,
                        "status": int(status),
                        "error": _safe_log_text(message),
                    }, level=logging.DEBUG)
            except Exception:
                pass
            self._send_json(status, {"ok": False, "error": message})

        def _reject_close(self, status: int, message: str) -> None:
            # Rejections that may leave a request body unread must close the
            # connection so the unread bytes cannot desync keep-alive.
            self.close_connection = True
            self._send_error_json(status, message)

        @staticmethod
        def _parse_authority(authority: str):
            if not authority:
                return None
            try:
                parsed = urlsplit("//" + authority)
                hostname = (parsed.hostname or "").lower()
                port = parsed.port
            except ValueError:
                return None
            if not hostname or parsed.username or parsed.password:
                return None
            if parsed.path or parsed.query or parsed.fragment:
                return None
            return hostname, 80 if port is None else port

        def _host_allowed(self):
            host = self._parse_authority(
                (self.headers.get("Host") or "").strip())
            if host is None:
                return None
            actual_port = int(self.server.server_address[1])
            if host[0] not in _LOOPBACK_HOSTS or host[1] != actual_port:
                return None
            return host

        def _origin_allowed(self, host) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            origin = origin.strip()
            if not origin or origin == "null":
                return False
            try:
                parsed = urlsplit(origin)
                if parsed.scheme != "http" or parsed.username or parsed.password:
                    return False
                if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                    return False
                hostname = (parsed.hostname or "").lower()
                port = parsed.port if parsed.port is not None else 80
            except ValueError:
                return False
            if hostname not in _LOOPBACK_HOSTS:
                return False
            return (hostname, port) == host

        def _content_type_is_json(self) -> bool:
            ctype = self.headers.get("Content-Type")
            if not ctype:
                return False
            base = ctype.split(";", 1)[0].strip().lower()
            return base == "application/json"

        def _read_json(self) -> dict:
            if self.headers.get("Transfer-Encoding") is not None:
                # Chunked bodies are not parsed; unread chunk bytes would
                # desync keep-alive, so refuse and close the connection.
                self.close_connection = True
                raise ValueError("Transfer-Encoding is not supported")
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self.close_connection = True
                raise ValueError("invalid Content-Length")
            if length < 0:
                self.close_connection = True
                raise ValueError("invalid Content-Length")
            if length > MAX_BODY:
                self.close_connection = True
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length else b""
            if not raw.strip():
                return {}

            def _reject_constant(value):
                raise ValueError(f"unsupported JSON constant: {value}")

            try:
                data = json.loads(raw.decode("utf-8"),
                                  parse_constant=_reject_constant)
            except Exception as exc:
                raise ValueError(f"invalid JSON: {exc}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def do_GET(self):
            return self._dispatch("GET", self._handle_get)

        def _handle_get(self):
            if self._host_allowed() is None:
                self._reject_close(403, "forbidden host")
                return
            path = urlparse(self.path).path
            if path == "/api/snapshot":
                self._send_json(200, owner.controller.snapshot())
                return
            if path == "/api/settings":
                try:
                    self._send_json(200, owner.controller.get_settings())
                except Exception as exc:
                    _log_webui_exception("settings_read_error", exc)
                    self._send_error_json(500, redact(str(exc)))
                return
            if path == "/api/events":
                self._serve_sse()
                return
            if path.startswith("/api/"):
                self._send_error_json(404, "unknown API endpoint")
                return
            self._serve_static(path)

        def _serve_static(self, path: str) -> None:
            static = owner.static_dir.resolve()
            rel = "index.html" if path in ("", "/", "/index.html") \
                else unquote(path.lstrip("/"))
            target = (static / rel).resolve()
            try:
                target.relative_to(static)
            except ValueError:
                self._send_error_json(403, "forbidden path")
                return
            if not target.is_file():
                # SPA fallback for extensionless app routes.
                if "." not in Path(rel).name and (static / "index.html").is_file():
                    target = static / "index.html"
                else:
                    self._send_error_json(404, "not found")
                    return
            try:
                body = target.read_bytes()
            except OSError:
                self._send_error_json(404, "not found")
                return
            suffix = target.suffix.lower()
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".js": "text/javascript; charset=utf-8",
                ".mjs": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".woff2": "font/woff2",
                ".woff": "font/woff",
                ".json": "application/json",
                ".ico": "image/x-icon",
            }.get(suffix) or mimetypes.guess_type(str(target))[0] \
                or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if target.name == "index.html":
                self.send_header("Cache-Control", "no-cache")
            else:
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            self.end_headers()
            self.wfile.write(body)

        def _serve_sse(self) -> None:
            controller = owner.controller
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = controller.subscribe()

            def emit(event: str, data) -> None:
                payload = (f"event: {event}\n"
                           f"data: {json.dumps(data)}\n\n").encode("utf-8")
                self.wfile.write(payload)
                self.wfile.flush()

            try:
                self.wfile.write(b"retry: 1500\n\n")
                emit("snapshot", controller.snapshot())
                while not owner.quit_event.is_set():
                    try:
                        item = q.get(timeout=10.0)
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        emit("shutdown", {"ok": True})
                        break
                    emit(str(item.get("type") or "message"), item)
            except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                pass
            finally:
                controller.unsubscribe(q)
                self.close_connection = True

        def do_POST(self):
            return self._dispatch("POST", self._handle_post)

        def _handle_post(self):
            path = urlparse(self.path).path
            controller = owner.controller
            host = self._host_allowed()
            if host is None:
                self._reject_close(403, "forbidden host")
                return
            if not self._origin_allowed(host):
                self._reject_close(403, "forbidden origin")
                return
            if self.headers.get("Transfer-Encoding") is not None:
                self._reject_close(400, "Transfer-Encoding is not supported")
                return
            if not self._content_type_is_json():
                self._reject_close(415,
                                   "Content-Type must be application/json")
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_error_json(400, str(exc))
                return

            if path == "/api/run":
                try:
                    instruction = _require_str_field(data, "instruction")
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                ok, err = controller.submit(instruction)
                if not ok:
                    self._send_error_json(409, err)
                    return
                self._send_json(200, {"ok": True,
                                      "snapshot": controller.snapshot()})
            elif path == "/api/steer":
                try:
                    text = _require_str_field(data, "text")
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                ok, err = controller.steer(text)
                if not ok:
                    self._send_error_json(409, err)
                    return
                self._send_json(200, {"ok": True})
            elif path == "/api/stop":
                controller.stop()
                self._send_json(200, {"ok": True,
                                      "snapshot": controller.snapshot()})
            elif path == "/api/speed":
                try:
                    speed = controller.set_speed(data.get("value"))
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                self._send_json(200, {"ok": True, "speed": speed})
            elif path == "/api/mode":
                try:
                    mode = _require_str_field(data, "mode")
                    mode = controller.set_mode(mode)
                except ValueError as exc:
                    status = 409 if "running" in str(exc).lower() else 400
                    self._send_error_json(status, str(exc))
                    return
                self._send_json(200, {"ok": True, "mode": mode,
                                      "state": controller.state()})
            elif path == "/api/confirm":
                try:
                    request_id = _require_str_field(data, "requestId")
                    approve = data.get("approve")
                    if type(approve) is not bool:
                        raise ValueError("approve must be a boolean")
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                ok, err = controller.confirm(request_id, approve)
                if not ok:
                    self._send_error_json(409, err)
                    return
                self._send_json(200, {"ok": True})
            elif path == "/api/listen":
                if "enabled" in data:
                    if type(data.get("enabled")) is not bool:
                        self._send_error_json(
                            400, "enabled must be a boolean")
                        return
                    enabled = data.get("enabled")
                else:
                    enabled = None
                for key in data:
                    if key != "enabled":
                        self._send_error_json(
                            400, f"unknown field: {key!r}")
                        return
                try:
                    active = controller.set_listening(enabled)
                except Exception as exc:
                    self._send_error_json(400, redact(str(exc)))
                    return
                self._send_json(200, {
                    "ok": True,
                    "listening": active,
                    "state": controller.state(),
                    "snapshot": controller.snapshot(),
                })
            elif path == "/api/settings":
                try:
                    saved = controller.update_settings(data)
                except _SettingsBusyError as exc:
                    self._send_error_json(409, str(exc))
                    return
                except ValueError as exc:
                    self._send_error_json(400, redact(str(exc)))
                    return
                except Exception as exc:
                    _log_webui_exception("settings_handler_error", exc)
                    self._send_error_json(
                        500, redact(f"Could not update settings: "
                                    f"{type(exc).__name__}"))
                    return
                self._send_json(200, {
                    "ok": True,
                    "settings": saved,
                    "state": controller.state(),
                    "snapshot": controller.snapshot(),
                })
            elif path == "/api/models":
                try:
                    result = controller.fetch_models(data)
                except ValueError as exc:
                    self._send_error_json(400, redact(str(exc)))
                    return
                except Exception as exc:
                    _log_webui_exception("models_fetch_error", exc)
                    self._send_error_json(
                        502, redact(f"model fetch failed: "
                                    f"{type(exc).__name__}"))
                    return
                self._send_json(200, {
                    "ok": True,
                    "models": result.get("models", []),
                    "fallback": bool(result.get("fallback", False)),
                    "error": result.get("error"),
                    "defaultModel": settings_store.DEFAULT_MODEL,
                    "defaultModelLabel": settings_store.DEFAULT_MODEL_LABEL,
                    "modelMetadata": {
                        model: dict(settings_store._MODEL_METADATA.get(model, {}))
                        for model in result.get("models", [])
                    },
                })
            elif path == "/api/dexter/test":
                dexter_started = time.perf_counter()
                url = data.get("url", data.get("dexter_url", ""))
                if url is not None and not isinstance(url, str):
                    _log_webui("dexter_test", {
                        "url": "",
                        "ok": False,
                        "reachable": False,
                        "status": "validation_error",
                        "error": "url must be a string",
                    }, level=logging.WARNING)
                    self._send_error_json(400, "url must be a string")
                    return
                if url is None or not str(url).strip():
                    url = settings_store.load_settings().get(
                        "dexter_url", settings_store.DEFAULT_SETTINGS["dexter_url"])
                try:
                    status = settings_store.dexter_connection_status(str(url))
                except Exception as exc:
                    _log_webui_exception("dexter_test_error", exc,
                                         url=_safe_log_endpoint(url))
                    _log_webui("dexter_test", {
                        "url": _safe_log_endpoint(url),
                        "ok": False,
                        "reachable": False,
                        "status": "error",
                        "error": _safe_log_text(f"{type(exc).__name__}: {exc}"),
                        "duration_ms": round(
                            (time.perf_counter() - dexter_started) * 1000.0, 3),
                    }, level=logging.WARNING)
                    self._send_error_json(
                        400, redact(f"dexter check failed: {exc}"))
                    return
                _log_webui("dexter_test", {
                    "url": _safe_log_endpoint(url),
                    "ok": bool(status.get("ok")),
                    "reachable": bool(status.get("reachable")),
                    "status": str(status.get("status") or ""),
                    "error": (_safe_log_text(status.get("error"))
                              if status.get("error") else None),
                    "model_status": status.get("modelStatus"),
                    "model_kind": status.get("modelKind"),
                    "duration_ms": round(
                        (time.perf_counter() - dexter_started) * 1000.0, 3),
                }, level=(logging.INFO if status.get("ok")
                          else logging.WARNING))
                self._send_json(200, {"ok": bool(status.get("ok")), **status})
            elif path == "/api/quit":
                _log_webui("quit_requested", {"status": "ok"},
                           level=logging.DEBUG)
                self._send_json(200, {"ok": True})
                threading.Timer(0.05, owner.request_quit).start()
            else:
                self._send_error_json(404, "unknown API endpoint")

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class WebUiServer:
    """Owns the HTTP server thread around a WebUiController."""

    def __init__(self, controller: WebUiController, static_dir: Path | str = STATIC_DIR,
                 host: str = "127.0.0.1", port: int = 0,
                 start_poller: bool = True):
        self.controller = controller
        self.static_dir = Path(static_dir)
        self.host = host
        self.requested_port = int(port)
        self.start_poller = start_poller
        self.httpd: _Server | None = None
        self.thread: threading.Thread | None = None
        self._port: int | None = None
        self.quit_event = threading.Event()
        self.voice_listener = None
        self.listen_watcher = None

    @property
    def url(self) -> str:
        if self._port is None:
            raise RuntimeError("server is not started")
        return f"http://{self.host}:{self._port}"

    def request_quit(self) -> None:
        self.quit_event.set()
        _log_webui("quit", {"status": "requested"}, level=logging.DEBUG)

    def start(self) -> "WebUiServer":
        try:
            self.httpd = _Server((self.host, self.requested_port),
                                 _make_handler(self))
            self._port = int(self.httpd.server_address[1])
            self.thread = threading.Thread(
                target=self.httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                daemon=True, name="openskydive-webui-http")
            self.thread.start()
            if self.start_poller:
                self.controller.start_poller()
        except Exception as exc:
            _log_webui_exception("server_start_error", exc, host=self.host,
                                 requested_port=self.requested_port)
            raise
        _log_webui("server_start", {
            "host": self.host,
            "requested_port": self.requested_port,
            "port": self._port,
            "url": self.url,
            "start_poller": bool(self.start_poller),
            "status": "ok",
        }, level=logging.INFO)
        return self

    def stop(self) -> None:
        self.quit_event.set()
        listener = self.voice_listener
        self.voice_listener = None
        listener_stopped = False
        if listener is not None:
            try:
                listener.stop()
                listener_stopped = True
            except Exception as exc:
                _log_webui_exception("server_voice_listener_error", exc)
        watcher = self.listen_watcher
        self.listen_watcher = None
        watcher_stopped = False
        if watcher is not None:
            try:
                watcher.stop_watching()
                watcher_stopped = True
            except Exception as exc:
                _log_webui_exception("server_listen_watcher_error", exc)
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception as exc:
                _log_webui_exception("server_http_shutdown_error", exc)
            try:
                self.httpd.server_close()
            except Exception as exc:
                _log_webui_exception("server_http_close_error", exc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        try:
            self.controller.close()
        except Exception as exc:
            _log_webui_exception("server_controller_close_error", exc)
        try:
            url = self.url if self._port is not None else ""
        except Exception:
            url = ""
        _log_webui("server_stop", {
            "host": self.host,
            "port": self._port,
            "url": url,
            "status": "ok",
            "voice_listener_stopped": listener_stopped,
            "listen_watcher_stopped": watcher_stopped,
        }, level=logging.INFO)


_BROWSERS = ("google-chrome", "chromium", "chromium-browser",
             "brave-browser", "microsoft-edge")


def find_browser() -> str | None:
    for name in _BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    return None


def web_assets_ready(static_dir: Path = STATIC_DIR) -> bool:
    return (Path(static_dir) / "index.html").is_file()


def run_web_gui(session, listen_mode: str | None = None, *,
                open_browser: bool = True, host: str = "127.0.0.1",
                port: int = 0, browser: str | None = None,
                static_dir: Path | str = STATIC_DIR):
    """Serve the web UI and open it in a chromeless browser window.

    Blocks until the browser window closes (or /api/quit). With
    open_browser=False returns the started WebUiServer for tests/tools."""
    if not web_assets_ready(Path(static_dir)):
        _log_webui("startup_error", {
            "reason": "static_assets_missing",
            "static_dir": _safe_log_text(static_dir),
        }, level=logging.WARNING)
        raise BackendUnavailable(
            "web UI static assets missing; build them once with "
            "'npm --prefix web install && npm --prefix web run build'")
    controller = WebUiController(session)
    controller.listen_mode = str(listen_mode or "off")
    _log_webui("run_start", {
        "host": host,
        "requested_port": port,
        "listen_mode": listen_mode,
        "open_browser": bool(open_browser),
        "static_dir": _safe_log_text(static_dir),
        "browser": os.path.basename(browser) if browser else None,
    }, level=logging.INFO)
    watchers = []
    watcher = None
    if listen_mode:
        try:
            if start_listen_shortcut is not None:
                watcher, shortcut_status, shortcut_reason = \
                    start_listen_shortcut(session, mode=listen_mode)
            else:
                from .globalkey import start_listen_watcher
                watcher = start_listen_watcher(session, mode=listen_mode)
                shortcut_status = "active" if watcher is not None else \
                    "unavailable"
                shortcut_reason = None if watcher is not None else \
                    "global shortcut listener unavailable"
        except Exception as exc:
            watcher = None
            shortcut_status = "unavailable"
            shortcut_reason = redact(
                f"global shortcut failed ({type(exc).__name__})")
            _log_webui_exception("voice_shortcut_error", exc,
                                 listen_mode=listen_mode)
        controller.global_shortcut = shortcut_status
        controller.global_shortcut_reason = shortcut_reason
        _log_webui("voice_shortcut", {
            "listen_mode": listen_mode,
            "status": shortcut_status,
            "reason": (_safe_log_text(shortcut_reason)
                       if shortcut_reason else None),
        }, level=logging.DEBUG)
        if watcher is not None:
            watchers.append(watcher)
        if shortcut_reason:
            try:
                print(f"[web-gui-voice] shortcut {shortcut_status}: "
                      f"{shortcut_reason}", flush=True)
            except Exception:
                pass
    else:
        controller.global_shortcut = "off"
        controller.global_shortcut_reason = None

    listener = None
    try:
        if GuiVoiceListener is not None:
            def _voice_text(text):
                if not controller.running:
                    ok, err = controller.submit(text, input_mode="voice")
                    _log_webui("voice_transcript", {
                        "submitted": bool(ok),
                        "ok": bool(ok),
                        "input_mode": "voice",
                        "error": _safe_log_text(err) if err else None,
                        "reason": None if ok else (
                            _safe_log_text(err) if err else "rejected"),
                        **_text_fields(text, key="transcript"),
                    }, level=logging.INFO if ok else logging.DEBUG)
                    if not ok and err:
                        try:
                            print(f"[web-gui-voice] {err}", flush=True)
                        except Exception:
                            pass
                else:
                    _log_webui("voice_transcript", {
                        "submitted": False,
                        "ok": False,
                        "input_mode": "voice",
                        "error": None,
                        "reason": "busy",
                        **_text_fields(text, key="transcript"),
                    }, level=logging.DEBUG)

            listener = GuiVoiceListener(
                session, _voice_text,
                busy=lambda: bool(controller.running),
                log=lambda m: print(f"[web-gui-voice] {m}", flush=True))
            listener.start()
            controller.voice_listener = listener
            _log_webui("voice_listener_start", {
                "listen_mode": controller.listen_mode,
                "status": "started",
            }, level=logging.DEBUG)
    except Exception as exc:
        listener = None
        _log_webui_exception("voice_listener_error", exc,
                             listen_mode=controller.listen_mode)
        try:
            print(f"[web-gui-voice] listener unavailable: {exc}",
                  flush=True)
        except Exception:
            pass

    server = WebUiServer(controller, static_dir=static_dir, host=host,
                         port=port)
    server.voice_listener = listener
    server.listen_watcher = watcher
    try:
        server.start()
    except Exception:
        server.stop()
        raise
    if not open_browser:
        return server
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        _log_webui("browser_error", {
            "reason": "no_display",
            "status": "error",
            "error": "DISPLAY/WAYLAND_DISPLAY not set",
        }, level=logging.WARNING)
        server.stop()
        raise BackendUnavailable(
            "web GUI requires DISPLAY (or WAYLAND_DISPLAY) to open the "
            "Chrome/Chromium Flight Deck window")
    browser = browser or find_browser()
    if not browser:
        _log_webui("browser_error", {
            "reason": "no_browser_found",
            "status": "error",
            "error": "no Chrome/Chromium browser found",
        }, level=logging.WARNING)
        server.stop()
        raise BackendUnavailable(
            "no Chrome/Chromium browser found to open the OpenSkydive web "
            "UI (install google-chrome or chromium)")

    profile = tempfile.mkdtemp(prefix="openskydive-webui-")
    proc = None
    try:
        print(f"OpenSkydive web UI: {server.url}", flush=True)
        args = [
            browser,
            f"--app={server.url}",
            "--window-size=1280,880",
            "--class=OpenSkydive",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--disable-features=Translate,MediaRouter",
        ]
        if os.geteuid() == 0:
            args.append("--no-sandbox")
        try:
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except Exception as exc:
            _log_webui_exception("browser_error", exc,
                                 browser=os.path.basename(browser),
                                 url=server.url)
            raise
        _log_webui("browser_launch", {
            "browser": os.path.basename(browser),
            "url": server.url,
            "profile": os.path.basename(profile),
            "sandbox": os.geteuid() == 0,
            "pid": proc.pid,
            "status": "launched",
        }, level=logging.INFO)
        while proc.poll() is None and not server.quit_event.is_set():
            time.sleep(0.15)
        if server.quit_event.is_set() and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    finally:
        if listener is not None:
            try:
                listener.stop()
            except Exception as exc:
                _log_webui_exception("run_listener_stop_error", exc)
        for w in watchers:
            try:
                w.stop_watching()
            except Exception as exc:
                _log_webui_exception("run_watcher_stop_error", exc)
        server.stop()
        shutil.rmtree(profile, ignore_errors=True)
        _log_webui("run_stop", {
            "status": "ok",
            "url": server.url if server._port is not None else "",
            "browser": os.path.basename(browser) if browser else None,
        }, level=logging.INFO)
    return server
