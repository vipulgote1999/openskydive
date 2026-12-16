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
import math
import mimetypes
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

from .frames import BackendUnavailable
from .gui import _log_result, _result_summary, parse_speed

STATIC_DIR = Path(__file__).resolve().parent / "webui" / "static"
MAX_BODY = 64 * 1024
_EVENT_SKIP = {"instruction", "input_mode", "perceived"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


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
        # Lock order: _confirm_lock before _lock whenever both are held.
        self._confirm_lock = threading.Lock()
        self._confirm_event = threading.Event()
        self._pending_confirm: dict | None = None
        self._confirm_decision: bool | None = None
        self._confirm_seq = 0
        self._confirm_local = threading.local()
        self._install_listener()
        self._install_confirmer()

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

    def _confirm_timeout_seconds(self) -> float:
        """Configured approval timeout, sanitized (explicit 0 allowed)."""
        raw = getattr(getattr(self.session, "config", None),
                      "confirm_timeout_s", 30.0)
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

    def _deny_pending_locked(self) -> bool:
        """Permanently deny and clear any pending approval (lock held)."""
        pending = self._pending_confirm
        if pending is None:
            return False
        self._pending_confirm = None
        self._confirm_decision = False
        self._confirm_event.set()
        return True

    def _ask_confirmation(self, action) -> bool:
        """Blocking confirmer called from the session worker thread; asks
        the browser over SSE and waits for /api/confirm (auto-deny on
        timeout). Never performs the action itself."""
        timeout = self._confirm_timeout_seconds()
        self._confirm_local.last_timeout_action = None
        with self._confirm_lock:
            with self._lock:
                stopped_before = self._closed or self._turn_stopped
            if stopped_before:
                return False
            self._confirm_seq += 1
            req_id = f"confirm-{self._confirm_seq}"
            req = {
                "id": req_id,
                "action": action.describe(),
                "kind": str(getattr(action, "kind", "")),
                "reason": ("This action is risky and needs your approval "
                           "before it runs."),
                "timeoutSeconds": timeout,
                "requestedAt": time.time(),
            }
            self._pending_confirm = req
            self._confirm_decision = None
            self._confirm_event.clear()
            # Broadcast while holding _confirm_lock so no confirm/stop can
            # resolve the request before the card has been announced.
            self._broadcast({"type": "confirm_request", "request": dict(req)})
        got = self._confirm_event.wait(timeout)
        timed_out = not got
        with self._confirm_lock:
            # A stop/close resolves pending to False under this lock and
            # clears it; only the single resolution accepted by confirm()
            # or stop() can set the decision.  Re-check stop/close here so
            # an approval accepted just before stop cannot run after it.
            approved = bool(self._confirm_decision) if got else False
            with self._lock:
                if self._closed or self._turn_stopped:
                    approved = False
            if self._pending_confirm is not None and \
                    self._pending_confirm.get("id") == req_id:
                self._pending_confirm = None
            self._confirm_decision = None
            self._confirm_event.clear()
            if timed_out:
                self._confirm_local.last_timeout_action = action.describe()
            # Broadcast under the lock for the same ordering guarantee as
            # confirm_request: a follow-up request cannot overtake this one.
            self._broadcast({
                "type": "confirm_resolved",
                "requestId": req_id,
                "approved": approved,
                "timedOut": timed_out,
            })
        return approved

    def confirm(self, request_id: str, approve: bool):
        """Resolve a pending approval card request. Returns (ok, error)."""
        if not isinstance(request_id, str) or not request_id:
            return False, "Approval request id is required"
        if type(approve) is not bool:
            return False, "Approval decision must be a boolean"
        with self._confirm_lock:
            pending = self._pending_confirm
            if pending is None:
                return False, "No approval is pending"
            if request_id != pending["id"]:
                return False, "Approval request id does not match"
            self._confirm_decision = approve
            self._pending_confirm = None
            self._confirm_event.set()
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
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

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
    def _model_status(self):
        try:
            from . import server_lifecycle as _sl
            return _sl.model_status()
        except Exception:
            return None, ""

    def _state_locked(self) -> dict:
        session = self.session
        provider = getattr(getattr(session, "config", None), "provider", None)
        provider_name = getattr(getattr(session, "provider", None), "name",
                                None) or getattr(provider, "name", None) or "mock"
        backend_name = getattr(getattr(session, "input_backend", None),
                               "name", None) or "synthetic"
        persistent = bool(getattr(session, "listening_active", False))
        level = getattr(session, "listening_level", None)
        listening = persistent or level is not None
        model_text, model_kind = self._model_status()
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
            "mode": str(getattr(getattr(session, "config", None), "mode", None)
                        or "drive"),
            "listening": bool(listening),
            "listeningActive": persistent,
            "listeningLevel": None if level is None else float(level),
            "speed": round(float(self.speed), 2),
            "provider": str(provider_name),
            "backend": str(backend_name),
            "model": model_text,
            "modelKind": model_kind,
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
            return False, "Instruction must be a non-empty string"
        text = instruction.strip()
        if not text:
            return False, "Instruction is empty"
        with self._confirm_lock:
            with self._lock:
                if self._closed:
                    return False, "Controller is closed"
                if self.running:
                    return False, "A task is already running"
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
        try:
            result = self._run_instruction(text, mode)
        except Exception as exc:  # surfaced in UI, never crashes the server
            result = f"error: {exc}"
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
                            # Any non-None stopped_by — including
                            # "unverified", a normal terminal SessionResult
                            # verdict — is reported as a stopped (not
                            # error) turn; status "error" is reserved for
                            # raised exceptions / string results.
                            turn["status"] = "stopped" if stopped else "done"
                            turn["stoppedBy"] = stopped
                            turn["summary"] = _result_summary(result)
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
            self._broadcast({"type": "turn_finished", "turnId": turn_id,
                             "turn": finished, "snapshot": snap})
        finally:
            with self._lock:
                try:
                    self._run_threads.remove(threading.current_thread())
                except ValueError:
                    pass

    def stop(self) -> None:
        # Unblock a worker waiting on an approval card: stopping always
        # permanently denies the pending risky action and rejects any
        # late/concurrent confirm().
        with self._confirm_lock:
            self._deny_pending_locked()
            with self._lock:
                if self.running:
                    self._turn_stopped = True
        try:
            self.session.stop()
        except Exception:
            pass
        self._broadcast({"type": "state", "state": self.state()})

    def steer(self, text):
        """Queue mid-task steering. Returns (ok, error_message)."""
        if not isinstance(text, str):
            return False, "Steer text must be a non-empty string"
        text = text.strip()
        if not text:
            return False, "Steer text is empty"
        if not self.running:
            return False, "No task is running"
        fn = getattr(self.session, "queue_steer", None)
        if not callable(fn):
            return False, "This session does not support steering"
        try:
            fn(text)
        except Exception as exc:
            return False, str(exc)
        return True, ""

    def set_speed(self, value) -> float:
        speed = parse_speed(value)
        self.session.set_cursor_speed(speed)
        with self._lock:
            self.speed = speed
        self._broadcast({"type": "state", "state": self.state()})
        return speed

    def set_mode(self, mode: str) -> str:
        """Switch control mode while idle: drive | dry-run | guide.

        Checking ``running`` and applying the mode change happen atomically
        under the controller lock so submit() cannot start a turn midway."""
        with self._lock:
            if self.running:
                raise ValueError("Cannot change mode while a task is running")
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
                       state.get("speed"), state.get("provider"),
                       state.get("backend"), state.get("model"),
                       state.get("modelKind"))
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
            self._deny_pending_locked()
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


def _make_handler(owner: "WebUiServer"):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "OpenSkydiveWebUI/1.0"

        def log_message(self, fmt, *args):  # keep stdout clean
            pass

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
            if self._host_allowed() is None:
                self._reject_close(403, "forbidden host")
                return
            path = urlparse(self.path).path
            if path == "/api/snapshot":
                self._send_json(200, owner.controller.snapshot())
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
            elif path == "/api/quit":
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

    @property
    def url(self) -> str:
        if self._port is None:
            raise RuntimeError("server is not started")
        return f"http://{self.host}:{self._port}"

    def request_quit(self) -> None:
        self.quit_event.set()

    def start(self) -> "WebUiServer":
        self.httpd = _Server((self.host, self.requested_port),
                             _make_handler(self))
        self._port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
            daemon=True, name="openskydive-webui-http")
        self.thread.start()
        if self.start_poller:
            self.controller.start_poller()
        return self

    def stop(self) -> None:
        self.quit_event.set()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        try:
            self.controller.close()
        except Exception:
            pass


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
        raise BackendUnavailable(
            "web UI static assets missing; build them once with "
            "'npm --prefix web install && npm --prefix web run build'")
    controller = WebUiController(session)
    server = WebUiServer(controller, static_dir=static_dir, host=host,
                         port=port).start()
    if not open_browser:
        return server
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        server.stop()
        raise BackendUnavailable(
            "web GUI requires DISPLAY (or WAYLAND_DISPLAY) to open a "
            "browser window; Tk fallback needs tkinter + DISPLAY")
    browser = browser or find_browser()
    if not browser:
        server.stop()
        raise BackendUnavailable(
            "no Chrome/Chromium browser found to open the OpenSkydive web "
            "UI (install google-chrome or chromium, or use --gui-backend tk)")

    watchers = []
    listener = None
    if listen_mode:
        try:
            from .globalkey import start_listen_watcher
            watcher = start_listen_watcher(session, mode=listen_mode)
            if watcher is not None:
                watchers.append(watcher)
        except Exception:
            pass
        try:
            from .gui_voice import GuiVoiceListener

            def _voice_text(text):
                if not controller.running:
                    controller.submit(text, input_mode="voice")

            listener = GuiVoiceListener(
                session, _voice_text,
                busy=lambda: bool(controller.running),
                log=lambda m: print(f"[web-gui-voice] {m}", flush=True))
            listener.start()
        except Exception as exc:
            listener = None
            try:
                print(f"[web-gui-voice] listener unavailable: {exc}",
                      flush=True)
            except Exception:
                pass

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
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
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
            except Exception:
                pass
        for w in watchers:
            try:
                w.stop_watching()
            except Exception:
                pass
        server.stop()
        shutil.rmtree(profile, ignore_errors=True)
    return server
