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
import json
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
from urllib.parse import unquote, urlparse

from .frames import BackendUnavailable
from .gui import _log_result, _result_summary, parse_speed

STATIC_DIR = Path(__file__).resolve().parent / "webui" / "static"
MAX_BODY = 64 * 1024
_EVENT_SKIP = {"instruction", "input_mode", "perceived"}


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
        self._confirm_lock = threading.Lock()
        self._confirm_event = threading.Event()
        self._pending_confirm: dict | None = None
        self._confirm_decision: bool | None = None
        self._confirm_seq = 0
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

    def _ask_confirmation(self, action) -> bool:
        """Blocking confirmer called from the session worker thread; asks
        the browser over SSE and waits for /api/confirm (auto-deny on
        timeout). Never performs the action itself."""
        timeout = float(getattr(getattr(self.session, "config", None),
                                "confirm_timeout_s", 30.0) or 30.0)
        with self._confirm_lock:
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
        self._broadcast({"type": "confirm_request", "request": dict(req)})
        got = self._confirm_event.wait(timeout)
        with self._confirm_lock:
            approved = bool(self._confirm_decision) if got else False
            pending = self._pending_confirm
            self._pending_confirm = None
            self._confirm_decision = None
        self._broadcast({
            "type": "confirm_resolved",
            "requestId": req_id,
            "approved": approved,
            "timedOut": not got,
        })
        return approved

    def confirm(self, request_id: str, approve: bool):
        """Resolve a pending approval card request. Returns (ok, error)."""
        with self._confirm_lock:
            pending = self._pending_confirm
            if pending is None:
                return False, "No approval is pending"
            if request_id and str(request_id) != pending["id"]:
                return False, "Approval request id does not match"
            self._confirm_decision = bool(approve)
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
        return {
            "turns": copy.deepcopy(self.turns),
            "state": self._state_locked(),
            "pendingConfirm": copy.deepcopy(getattr(self, "_pending_confirm", None)),
            "now": time.time(),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    # -- actions --------------------------------------------------------
    def submit(self, instruction, input_mode: str = "text"):
        """Start a run. Returns (ok, error_message)."""
        text = (instruction or "").strip()
        if not text:
            return False, "Instruction is empty"
        with self._lock:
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
            self._active_turn_id = turn_id
            snap = self._snapshot_locked()
        self._broadcast({"type": "turn_started", "turnId": turn_id,
                         "turn": copy.deepcopy(turn), "snapshot": snap})
        threading.Thread(target=self._execute, args=(text, input_mode, turn_id),
                         daemon=True, name="openskydive-webui-run").start()
        return True, ""

    def _execute(self, text: str, mode: str, turn_id: str) -> None:
        try:
            try:
                result = self.session.run_instruction(text, input_mode=mode)
            except TypeError:
                result = self.session.run_instruction(text)
        except Exception as exc:  # surfaced in UI, never crashes the server
            result = f"error: {exc}"
        with self._lock:
            turn = next((t for t in self.turns if t["id"] == turn_id), None)
            self.running = False
            self.last_result = result
            if turn is not None:
                if isinstance(result, str):
                    turn["status"] = "error"
                    turn["summary"] = result[:200]
                    turn["error"] = result
                else:
                    stopped = getattr(result, "stopped_by", None)
                    turn["status"] = "stopped" if stopped else "done"
                    turn["stoppedBy"] = stopped
                    turn["summary"] = _result_summary(result)
                    turn["executed"] = list(getattr(result, "executed", []) or [])
                    turn["wouldExecute"] = list(
                        getattr(result, "would_execute", []) or [])
                    turn["blocked"] = list(getattr(result, "blocked", []) or [])
                    turn["denied"] = list(getattr(result, "denied", []) or [])
                turn["finishedAt"] = time.time()
            finished = copy.deepcopy(turn) if turn is not None else None
            snap = self._snapshot_locked()
        try:
            _log_result(text, result)
        except Exception:
            pass
        self._broadcast({"type": "turn_finished", "turnId": turn_id,
                         "turn": finished, "snapshot": snap})

    def stop(self) -> None:
        # Unblock a worker waiting on an approval card: stopping always
        # counts as denying the pending risky action.
        with getattr(self, "_confirm_lock", threading.Lock()):
            pending = getattr(self, "_pending_confirm", None)
            if pending is not None:
                self._confirm_decision = False
                self._confirm_event.set()
        try:
            self.session.stop()
        except Exception:
            pass
        self._broadcast({"type": "state", "state": self.state()})

    def steer(self, text):
        """Queue mid-task steering. Returns (ok, error_message)."""
        text = (text or "").strip()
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
        """Switch control mode while idle: drive | dry-run | guide."""
        if self.running:
            raise ValueError("Cannot change mode while a task is running")
        setter = getattr(self.session, "set_mode", None)
        if callable(setter):
            mode = setter(mode)
        else:
            if mode not in ("drive", "dry-run", "guide"):
                raise ValueError(
                    f"unknown mode: {mode!r} (expected drive, dry-run or guide)")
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
        if self._closed:
            return
        self._closed = True
        self._stop_poller.set()
        with getattr(self, "_confirm_lock", threading.Lock()):
            if getattr(self, "_pending_confirm", None) is not None:
                self._confirm_decision = False
                try:
                    self._confirm_event.set()
                except Exception:
                    pass
        poller = self._poller
        if poller is not None and poller.is_alive():
            poller.join(timeout=1.0)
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
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json(status, {"ok": False, "error": message})

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                raise ValueError("invalid Content-Length")
            if length < 0 or length > MAX_BODY:
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length else b""
            if not raw.strip():
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"invalid JSON: {exc}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def do_GET(self):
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
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_error_json(400, str(exc))
                return

            if path == "/api/run":
                ok, err = controller.submit(str(data.get("instruction", "")))
                if not ok:
                    self._send_error_json(409, err)
                    return
                self._send_json(200, {"ok": True,
                                      "snapshot": controller.snapshot()})
            elif path == "/api/steer":
                ok, err = controller.steer(str(data.get("text", "")))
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
                    mode = controller.set_mode(str(data.get("mode", "")))
                except ValueError as exc:
                    status = 409 if "running" in str(exc).lower() else 400
                    self._send_error_json(status, str(exc))
                    return
                self._send_json(200, {"ok": True, "mode": mode,
                                      "state": controller.state()})
            elif path == "/api/confirm":
                ok, err = controller.confirm(str(data.get("requestId", "")),
                                             bool(data.get("approve", False)))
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
