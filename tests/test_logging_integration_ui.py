"""Logging integration tests for UI, settings, auth, voice and deciders.

Each test configures the structured logger into an isolated temporary
directory, shuts it down again in tearDown, and restores temporary env.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openskydive import (
    decide, gui, gui_voice, logging_utils as lu, ollaya, opencode_auth,
    settings as settings_store, voice,
)
from openskydive.actions import Action
from openskydive.ollaya import OllayaDecider
from openskydive.session import Event, SessionResult
from openskydive.webui import WebUiController, WebUiServer

_ENV_KEYS = (
    "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "OPENSKYDIVE_LOG_DIR", "OPENSKYDIVE_LOG_BODIES", "OPENSKYDIVE_CONFIG",
    "OPENSKYDIVE_NO_OPENCODE_AUTH", "OPENSKYDIVE_NO_DOTENV",
    "OPENSKYDIVE_ENV_FILE", "OPENCODE_API_KEY", "OPENAI_API_KEY",
    "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENSKYDIVE_MODEL",
    "OPENSKYDIVE_BACKEND", "OPENSKYDIVE_DEXTER_WS_URL",
    "OPENSKYDIVE_VERIFIER", "OPENSKYDIVE_DECIDER", "OPENSKYDIVE_GUI_STT",
    "OPENSKYDIVE_REASONING_EFFORT", "OPENSKYDIVE_STREAM",
    "OPENSKYDIVE_ALLOW_MOCK", "OPENSKYDIVE_RECORD_CMD",
    "OPENSKYDIVE_RECORD_STREAM_CMD", "OPENSKYDIVE_STT_CMD",
    "OPENSKYDIVE_STT_STREAM_CMD", "OPENSKYDIVE_ENV",
    "OLLAYA_API_KEY", "OPENSKYDIVE_OLLAYA_MODEL",
    "OPENSKYDIVE_OLLAYA_URL", "OPENSKYDIVE_OLLAYA_TIMEOUT",
    "OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD", "PATH", "LD_PRELOAD",
)


@contextlib.contextmanager
def patched_env(updates: dict, remove: tuple = ()):
    saved = {k: os.environ.get(k) for k in (*updates, *remove)}
    try:
        for key in remove:
            os.environ.pop(key, None)
        os.environ.update(updates)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _pcm_samples(n=800, value=1000):
    return b"".join(struct.pack("<h", value) for _ in range(n))


class _UiLogCase(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-ui-log-")
        self.tmp = Path(self._tmp.name)
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        clean = {
            "HOME": str(self.tmp / "home"),
            "OPENSKYDIVE_LOG_DIR": str(self.tmp / "env-logs"),
            "OPENSKYDIVE_CONFIG": str(self.tmp / "config.json"),
            "OPENSKYDIVE_NO_OPENCODE_AUTH": "1",
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "XDG_DATA_HOME": str(self.tmp / "xdg-data"),
        }
        for key in (
            "XDG_STATE_HOME", "OPENSKYDIVE_LOG_BODIES", "OPENSKYDIVE_NO_DOTENV",
            "OPENSKYDIVE_ENV_FILE", "OPENCODE_API_KEY", "OPENAI_API_KEY",
            "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENSKYDIVE_MODEL",
            "OPENSKYDIVE_BACKEND", "OPENSKYDIVE_DEXTER_WS_URL",
            "OPENSKYDIVE_VERIFIER", "OPENSKYDIVE_DECIDER",
            "OPENSKYDIVE_GUI_STT", "OPENSKYDIVE_REASONING_EFFORT",
            "OPENSKYDIVE_STREAM", "OPENSKYDIVE_ALLOW_MOCK",
            "OPENSKYDIVE_RECORD_CMD", "OPENSKYDIVE_RECORD_STREAM_CMD",
            "OPENSKYDIVE_STT_CMD", "OPENSKYDIVE_STT_STREAM_CMD",
            "OLLAYA_API_KEY", "OPENSKYDIVE_OLLAYA_MODEL",
            "OPENSKYDIVE_OLLAYA_URL", "OPENSKYDIVE_OLLAYA_TIMEOUT",
            "OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD", "OPENSKYDIVE_ENV",
        ):
            os.environ.pop(key, None)
        os.environ.update(clean)
        self.log_dir = self.tmp / "logs"
        self.state = None

    def tearDown(self):
        try:
            lu.shutdown_logging()
        finally:
            try:
                lu._context_var.set({})
            except Exception:
                pass
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self._tmp.cleanup()

    def configure(self, *, log_bodies=True):
        self.state = lu.configure_logging(
            log_dir=self.log_dir,
            log_bodies=log_bodies,
            console_level=logging.CRITICAL,
            argv=[],
        )
        self.assertTrue(self.state.enabled)
        return self.state

    def records(self):
        path = Path(self.state.jsonl_path)
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def raw(self):
        path = Path(self.state.jsonl_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def text_log(self):
        path = Path(self.state.text_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def records_for(self, event, *, type_=None, component=None):
        return [
            rec for rec in self.records()
            if rec.get("event") == event
            and (type_ is None or rec.get("type") == type_)
            and (component is None or rec.get("component") == component)
        ]

    def events(self):
        return [rec.get("event") for rec in self.records()]

    def assert_secret_absent(self, *secrets):
        raw = self.raw()
        text = self.text_log()
        for secret in secrets:
            self.assertNotIn(secret, raw, f"secret leaked into JSONL: {secret!r}")
            self.assertNotIn(secret, text, f"secret leaked into text log: {secret!r}")

    def assert_logs_clean(self, *secrets):
        raw = self.raw()
        lines = raw.splitlines()
        for line in lines:
            if line.strip():
                json.loads(line)
        lowered = raw.lower()
        self.assertNotIn("data:audio", lowered)
        self.assertNotIn("data:image", lowered)
        self.assertNotIn("base64", lowered)
        self.assertNotIn("\x00", raw)
        self.assert_secret_absent(*secrets)


class _FakeConfig:
    def __init__(self, **kwargs):
        self.cursor_speed = 1.0
        self.mode = "drive"
        self.confirm_via_ui = False
        self.confirm_timeout_s = 0.5
        self.decider = None
        self.verifier = None
        self.allow_mock = False
        for key, value in kwargs.items():
            setattr(self, key, value)


class _FakeSession:
    def __init__(self, *, provider=None, config=None, delay=0.0,
                 fail=False):
        self.delay = delay
        self.fail = fail
        self.runs = []
        self.stopped = 0
        self.speeds = []
        self.steers = []
        self.state = "idle"
        self.listening_level = None
        self.listening_active = False
        self.event_listener = None
        self.provider = provider or SimpleNamespace(
            name="openai-compatible", model="test-model",
            api_key="sk-session-fixture-key-123456")
        self.input_backend = SimpleNamespace(name="synthetic", list_windows=None)
        self.config = config or _FakeConfig()
        self.allow_mock = False

    def run_instruction(self, text, input_mode="text"):
        self.runs.append((text, input_mode))
        if self.fail:
            raise RuntimeError("boom")
        if self.delay:
            time.sleep(self.delay)
        if callable(self.event_listener):
            self.event_listener(Event("executed", "risk=0",
                                      "click x=10 y=20", {"x": 10, "y": 20}))
        return SessionResult(instruction=text,
                             executed=["click x=10 y=20"])

    def stop(self):
        self.stopped += 1

    def set_cursor_speed(self, speed):
        self.speeds.append(speed)
        self.config.cursor_speed = speed

    def queue_steer(self, text):
        self.steers.append(text)
        return len(self.steers)

    def start_listening(self):
        self.listening_active = True
        self.listening_level = 0.0

    def stop_listening(self):
        self.listening_active = False
        self.listening_level = None

    def set_mode(self, mode):
        self.config.mode = mode
        return mode


@contextlib.contextmanager
def _server(controller, static_dir, **kwargs):
    server = WebUiServer(controller, static_dir=static_dir, port=0,
                         start_poller=False, **kwargs).start()
    try:
        yield server
    finally:
        server.stop()


def _post_json(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


class TestWebUiLogging(_UiLogCase):
    def test_http_requests_sse_listen_confirm_error_and_dexter_logging(self):
        self.configure()
        secret = "sk-webui-secret-fixture-1234567890"
        query_secret = "querytoken-webui-secret-123456"
        static = self.tmp / "static"
        static.mkdir()
        (static / "index.html").write_text("ok", encoding="utf-8")
        config = _FakeConfig(confirm_via_ui=True, confirm_timeout_s=0.5)
        session = _FakeSession(
            provider=SimpleNamespace(name="openai-compatible",
                                     model="test-model", api_key=secret),
            config=config)
        session.guard = SimpleNamespace(confirmer=lambda action: False)
        ctl = WebUiController(session)

        # SSE subscriber connect/disconnect events.
        q = ctl.subscribe()
        ctl.unsubscribe(q)

        with _server(ctl, static) as server:
            status, body = _post_json(server.url + "/api/listen",
                                      {"enabled": True})
            self.assertEqual(status, 200)
            self.assertTrue(body["listening"])
            status, raw = _get(server.url + "/api/snapshot")
            self.assertEqual(status, 200)
            self.assertIn("state", json.loads(raw))
            status, _ = _get(server.url + "/")
            self.assertEqual(status, 200)
            try:
                _get(server.url + "/api/nope")
                self.fail("expected 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
            status, body = _post_json(server.url + "/api/dexter/test",
                                      {"url": "ws://127.0.0.1:8765/ws"})
            self.assertEqual(status, 200)

            # Confirm approval over HTTP while a worker waits on the card.
            decision_box = {}

            def _wait_for_confirm():
                decision_box["decision"] = ctl._ask_confirmation(
                    Action("send_message", {"text": "hi"}, "test"))

            worker = threading.Thread(target=_wait_for_confirm, daemon=True)
            worker.start()
            deadline = time.time() + 3
            pending = None
            while time.time() < deadline:
                pending = ctl.snapshot().get("pendingConfirm")
                if pending:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(pending)
            status, body = _post_json(
                server.url + "/api/confirm",
                {"requestId": pending["confirm_id"], "approve": True})
            self.assertEqual(status, 200, body)
            worker.join(timeout=3)
            self.assertTrue(decision_box["decision"].approved)

        # Timeout variant logs resolve/timeout.
        timeout_cfg = _FakeConfig(confirm_timeout_s=0.05)
        timeout_session = _FakeSession(config=timeout_cfg)
        timeout_ctl = WebUiController(timeout_session)
        result = timeout_ctl._ask_confirmation(
            Action("send_message", {"text": "later"}, "test"))
        self.assertTrue(result.timed_out)
        timeout_ctl.close()

        # HTTP requests: method/path/status/duration; static at DEBUG.
        http_recs = self.records_for("request", type_="http")
        self.assertTrue(http_recs)
        for rec in http_recs:
            data = rec["data"]
            self.assertIn("method", data)
            self.assertIn("path", data)
            self.assertIn("status", data)
            self.assertIn("duration_ms", data)
        self.assertTrue(any(r["data"]["method"] == "POST"
                            and r["data"]["path"] == "/api/confirm"
                            and r["data"]["status"] == 200
                            for r in http_recs))
        static_recs = [r for r in http_recs if r["data"]["path"] == "/"]
        self.assertTrue(static_recs)
        self.assertEqual(static_recs[0]["level"], "DEBUG")
        self.assertTrue(self.records_for("api_error"))
        self.assertEqual(self.records_for("api_error")[0]["data"]["status"], 404)

        self.assertTrue(self.records_for("sse_connect"))
        self.assertTrue(self.records_for("sse_disconnect"))
        listen = self.records_for("listen")[-1]
        self.assertTrue(listen["data"]["active"])
        self.assertEqual(listen["data"]["status"], "ok")

        req = self.records_for("confirm_request")
        self.assertTrue(req)
        req_data = req[0]["data"]
        for key in ("confirm_id", "reason", "source", "timed_out",
                    "timeout_s"):
            self.assertIn(key, req_data)
        approve = self.records_for("confirm_approve")
        self.assertTrue(approve)
        self.assertTrue(approve[0]["data"]["approved"])
        self.assertEqual(approve[0]["data"]["confirm_id"],
                         req_data["confirm_id"])
        resolves = self.records_for("confirm_resolve")
        outcomes = {r["data"].get("outcome") for r in resolves}
        self.assertIn("approved", outcomes)
        self.assertIn("timeout", outcomes)
        timeout_rec = next(r for r in resolves
                           if r["data"].get("outcome") == "timeout")
        self.assertTrue(timeout_rec["data"]["timed_out"])
        self.assertFalse(timeout_rec["data"]["approved"])
        self.assertEqual(timeout_rec["data"]["source"], "timeout")
        self.assertTrue(self.records_for("confirm_timeout"))

        dexter = self.records_for("dexter_test")
        self.assertTrue(dexter)
        self.assertIn("reachable", dexter[0]["data"])
        self.assertNotIn(query_secret, self.raw())
        self.assert_secret_absent(secret)
        self.assert_logs_clean(secret, query_secret)

    def test_settings_save_apply_models_fetch_and_auth_source_logging(self):
        self.configure()
        env_secret = "sk-env-settings-secret-1234567890"
        query_secret = "query-settings-token-1234567890"
        auth_token = "tok-opencode-auth-secret-1234567890"
        os.environ["OPENCODE_API_KEY"] = env_secret
        os.environ["OPENSKYDIVE_NO_OPENCODE_AUTH"] = "1"
        config = _FakeConfig()
        session = _FakeSession(config=config)
        ctl = WebUiController(session)
        fake_built = {
            "provider": SimpleNamespace(name="openai-compatible",
                                        model="model-x"),
            "provider_notice": "fake provider",
            "verifier": SimpleNamespace(name="heuristic"),
            "decider": SimpleNamespace(name="local"),
        }
        with mock.patch("openskydive.settings.build_components",
                        return_value=fake_built):
            saved = ctl.update_settings({
                "backend": "openai-compatible",
                "provider_preset": "opencode-go",
                "base_url": f"https://api.example.com/v1?api_key={query_secret}",
                "model": "model-x",
                "reasoning_effort": "low",
                "stream": True,
                "verifier": "heuristic",
                "decider": "local",
            })
        self.assertEqual(saved["backend"], "openai-compatible")
        apply_recs = self.records_for("settings_apply", component="webui")
        self.assertTrue(apply_recs)
        apply_data = apply_recs[-1]["data"]
        self.assertEqual(apply_data["key_source"], "env")
        self.assertTrue(apply_data["has_api_key"])
        self.assertIn("[redacted]", apply_data["base_url"])
        self.assertNotIn(query_secret, apply_data["base_url"])
        self.assertTrue(self.records_for("settings_save", component="webui"))
        self.assertTrue(self.records_for("settings_save", component="settings"))
        self.assertTrue(self.records_for("settings_load", component="settings"))
        self.assertTrue(self.records_for("settings_apply",
                                         component="settings"))
        # config.json must not gain env values it was not given.
        cfg_text = Path(os.environ["OPENSKYDIVE_CONFIG"]).read_text()
        self.assertNotIn(env_secret, cfg_text)

        # Provider rebuild logs masked key source without the key.
        settings_obj = {
            **settings_store.DEFAULT_SETTINGS,
            "backend": "openai-compatible",
            "base_url": f"https://api.example.com/v1?api_key={query_secret}",
            "model": "model-x",
        }
        with mock.patch("openskydive.settings.resolve_provider",
                        return_value=(SimpleNamespace(name="openai-compatible",
                                                      model="model-x"),
                                      "fake provider")):
            provider, notice = settings_store.build_provider(settings_obj)
        self.assertEqual(provider.name, "openai-compatible")
        build_events = self.records_for("provider_build",
                                        component="settings")
        self.assertTrue(build_events)
        build_data = build_events[-1]["data"]
        self.assertEqual(build_data["key_source"], "env")
        self.assertTrue(build_data["has_api_key"])
        self.assertIn("[redacted]", build_data["base_url"])

        # Model catalog fetch with a fake transport logs sanitized metadata.
        captured = {}

        def fake_transport(request, timeout):
            captured["url"] = request.full_url
            captured["auth"] = request.get_header("Authorization")
            return json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]})

        base = f"https://api.example.com/v1?token={query_secret}"
        models = settings_store.fetch_models(base, env_secret,
                                             transport=fake_transport)
        self.assertEqual(models, ["m1", "m2"])
        self.assertEqual(captured["auth"], f"Bearer {env_secret}")
        fetch_recs = self.records_for("models_fetch", component="settings")
        self.assertTrue(fetch_recs)
        fetch_data = fetch_recs[-1]["data"]
        self.assertEqual(fetch_data["status"], "ok")
        self.assertEqual(fetch_data["count"], 2)
        self.assertIn("[redacted]", fetch_data["endpoint"])
        self.assertNotIn(query_secret, fetch_data["endpoint"])
        self.assertNotIn("Authorization", self.raw())

        def failing_transport(request, timeout):
            raise RuntimeError(
                f"upstream 401 Authorization: Bearer {env_secret}")

        with self.assertRaises(settings_store.SettingsError):
            settings_store.fetch_models(base, env_secret,
                                        transport=failing_transport)
        failed_recs = self.records_for("models_fetch", component="settings")
        self.assertTrue(any(r["data"]["status"] == "error"
                            for r in failed_recs))

        # Dexter connection test logs outcome.
        with mock.patch("openskydive.server_lifecycle.port_ready",
                        return_value=True), mock.patch(
                "openskydive.server_lifecycle.model_status",
                return_value=("loaded", "loaded")):
            status = settings_store.dexter_connection_status(
                "ws://127.0.0.1:8765/ws")
        self.assertTrue(status["ok"])
        self.assertTrue(self.records_for("dexter_test",
                                         component="settings"))

        # OpenCode auth loader logs source label only, never the token.
        db_dir = self.tmp / "xdata" / "opencode"
        db_dir.mkdir(parents=True)
        db = db_dir / "opencode.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TABLE credential (id TEXT, integration_id TEXT, "
                "label TEXT, value TEXT, connector_id TEXT, method_id TEXT, "
                "active INTEGER, time_created INTEGER, time_updated INTEGER)")
            value = json.dumps({"type": "oauth", "access": auth_token,
                                "expires": time.time() + 3600})
            conn.execute("INSERT INTO credential VALUES "
                         "('id-1','opencode','test',?,NULL,NULL,1,1,1)",
                         (value,))
            conn.commit()
        finally:
            conn.close()
        os.chmod(db, 0o600)
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "xdata")
        os.environ.pop("OPENSKYDIVE_NO_OPENCODE_AUTH", None)
        os.environ.pop("OPENCODE_API_KEY", None)
        os.environ.pop("OPENAI_API_KEY", None)
        key, source = settings_store.resolve_api_key_with_source({})
        self.assertEqual(key, auth_token)
        self.assertTrue(source.startswith("opencode-auth"))
        auth_recs = self.records_for("credential_selected",
                                     component="opencode_auth")
        self.assertTrue(auth_recs)
        self.assertEqual(auth_recs[-1]["data"]["source"],
                         "opencode-auth:opencode.oauth")
        resolve_recs = self.records_for("api_key_resolve",
                                        component="settings")
        self.assertTrue(resolve_recs)
        self.assertEqual(resolve_recs[-1]["data"]["source"], "opencode-auth")
        self.assertNotIn("prefix", auth_recs[-1]["data"])
        self.assertNotIn("length", auth_recs[-1]["data"])
        self.assertNotIn("access", json.dumps(auth_recs[-1]["data"]))
        self.assert_secret_absent(env_secret, query_secret, auth_token)
        self.assert_logs_clean(env_secret, query_secret, auth_token)


class TestGuiLogging(_UiLogCase):
    def test_log_result_preserves_stdout_and_logs_structured_result(self):
        self.configure()
        secret = "sk-gui-secret-fixture-1234567890"
        lu.remember_secret(secret)
        result = SessionResult(
            instruction=f"click {secret}",
            executed=["click x=1 y=2"],
            denied=[],
            blocked=[],
            stopped_by=None,
            verified=True,
            verification_reason="screen changed",
            events=[Event("planner-done", "done"),
                    Event("verify", "done")],
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gui._log_result(f"click {secret}", result)
        printed = buf.getvalue()
        self.assertIn("[gui] ", printed)
        self.assertIn("executed=['click x=1 y=2']", printed)
        self.assertIn("stopped_by=None", printed)
        recs = self.records_for("result", type_="ui", component="gui")
        self.assertTrue(recs)
        data = recs[-1]["data"]
        self.assertEqual(data["executed"], ["click x=1 y=2"])
        self.assertEqual(data["stopped_by"], None)
        self.assertTrue(data["verified"])
        self.assertEqual(data["verification_reason"], "screen changed")
        self.assertIn("Done", data["summary"])
        self.assertTrue(any("planner-done" in item
                            for item in data["events"]))
        self.assertIn("instruction", data)
        self.assert_secret_absent(secret)
        # String results still print and log structured metadata.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gui._log_result("say hi", "hello there")
        self.assertIn("[gui] 'say hi' -> hello there", buf.getvalue())
        recs = self.records_for("result", type_="ui", component="gui")
        self.assertEqual(recs[-1]["data"]["result_type"], "string")
        self.assertEqual(recs[-1]["data"]["result"], "hello there")

    def test_controller_mock_block_submit_speed_stop_and_worker_error(self):
        self.configure()
        secret = "sk-controller-secret-1234567890"
        mock_session = _FakeSession(
            provider=SimpleNamespace(name="mock", model="mock",
                                     api_key=secret),
            config=_FakeConfig(allow_mock=False))
        ctl = gui.GuiController(mock_session)
        self.assertFalse(ctl.submit("do the thing"))
        rejected = self.records_for("submit_rejected", component="gui")
        self.assertTrue(rejected)
        self.assertEqual(rejected[-1]["data"]["reason"], "mock_blocked")
        self.assertTrue(rejected[-1]["data"]["mock_blocked"])
        self.assertEqual(mock_session.runs, [])

        session = _FakeSession(config=_FakeConfig())
        ctl = gui.GuiController(session)
        self.assertTrue(ctl.submit("click at 1,2"))
        self.assertTrue(ctl.pump())
        self.assertEqual(session.runs[0][0], "click at 1,2")
        self.assertTrue(self.records_for("submit", component="gui"))
        self.assertTrue(self.records_for("result", component="gui"))
        ctl.set_speed(2.0)
        self.assertTrue(self.records_for("speed", component="gui"))
        ctl.stop()
        self.assertTrue(self.records_for("stop", component="gui"))

        failing = _FakeSession(config=_FakeConfig(), fail=True)
        ctl = gui.GuiController(failing)
        self.assertTrue(ctl.submit("do it"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(ctl.pump())
        errors = self.records_for("worker_exception", component="gui")
        self.assertTrue(errors)
        self.assertIn("traceback", errors[-1]["data"])
        self.assert_secret_absent(secret)
        self.assert_logs_clean(secret)


class TestVoiceLogging(_UiLogCase):
    def test_transcriber_silence_transcript_and_hex_fallback_logging(self):
        self.configure()
        secret = "sk-voicetranscriber-secret-1234567890"

        class _FakeModel:
            def __init__(self, text="open editor"):
                self.text = text
                self.calls = []

            def transcribe(self, samples, language=None):
                self.calls.append((len(samples), language))
                return [SimpleNamespace(text=f" {self.text} ")], None

        model = _FakeModel("open editor")
        heard = gui_voice.VoiceTranscriber(
            model="tiny-test", model_factory=lambda: model,
            backend="whisper")
        pcm = _pcm_samples(800, 1000)
        self.assertEqual(heard.transcribe(pcm), "open editor")
        end = self.records_for("transcribe_end", component="gui_voice")
        self.assertTrue(end)
        data = end[-1]["data"]
        self.assertEqual(data["backend"], "whisper")
        self.assertEqual(data["model"], "tiny-test")
        self.assertEqual(data["transcript"], "open editor")
        self.assertIn("duration_ms", data)
        self.assertEqual(data["pcm_bytes"], len(pcm))
        self.assertNotIn("pcm", data)
        self.assertNotIn('"pcm":', self.raw())
        self.assertNotIn("audio_base64", self.raw())

        calls_before = len(model.calls)
        self.assertEqual(heard.transcribe(_pcm_samples(800, 0)), "")
        self.assertEqual(len(model.calls), calls_before)
        self.assertTrue(self.records_for("silence_gate_skip",
                                         component="gui_voice"))
        self.assertEqual(heard.transcribe(b""), "")
        self.assertTrue(self.records_for("transcribe_skip",
                                         component="gui_voice"))

        # Auto mode hex failure falls back to whisper and logs redacted error.
        fallback_model = _FakeModel("fallback words")
        fallback = gui_voice.VoiceTranscriber(
            model="tiny-fallback", model_factory=lambda: fallback_model,
            backend=None)
        with patched_env({"OPENSKYDIVE_GUI_STT": "auto"}), mock.patch(
                "openskydive.hex_stt.is_available", return_value=True), \
                mock.patch("openskydive.hex_stt.resolve_timeout",
                           return_value=1.0), \
                mock.patch("openskydive.hex_stt.backend_label",
                           return_value="Hex fake"), \
                mock.patch("openskydive.hex_stt.transcribe_pcm",
                           side_effect=RuntimeError(
                               f"hex exploded Authorization: Bearer {secret}")):
            self.assertEqual(fallback.transcribe(pcm), "fallback words")
        self.assertTrue(self.records_for("backend_error",
                                         component="gui_voice"))
        fallbacks = self.records_for("backend_fallback", component="gui_voice")
        self.assertTrue(fallbacks)
        self.assertEqual(fallbacks[-1]["data"]["from"], "hex")
        self.assertEqual(fallbacks[-1]["data"]["to"], "whisper")
        self.assertTrue(self.records_for("backend_select",
                                         component="gui_voice"))
        self.assert_secret_absent(secret)
        self.assert_logs_clean(secret)

    def test_listener_segments_gate_and_transcription_logging(self):
        self.configure()
        secret = "sk-listener-secret-1234567890"

        class _GateDecider:
            name = "fake-gate"
            backend = "fake-gate"
            addressed_threshold = 0.5

            def decide(self, questions, *, text="", state=None):
                return [
                    SimpleNamespace(name="addressed_to_agent", probability=0.9),
                    SimpleNamespace(name="intent_complete", probability=0.8),
                ]

        class _FailOpenDecider:
            name = "fail-open-gate"
            backend = "fail-open-gate"
            addressed_threshold = 0.5
            api_key = secret

            def decide(self, questions, *, text="", state=None):
                raise RuntimeError(f"boom Authorization: Bearer {secret}")

        session = SimpleNamespace(
            listening_active=True, listening_level=None,
            _set_listening=None,
            config=SimpleNamespace(decider=_GateDecider()))
        emitted = []
        logs = []
        listener = gui_voice.GuiVoiceListener(
            session, emitted.append, stt=SimpleNamespace(
                transcribe=lambda seg: "open the editor",
                backend_label=lambda: "fake-whisper",
                model_name="fake-model"),
            segment_s=0.01,
            source_factory=lambda: _FakeSource(
                [_pcm_samples(400, 900)] * 4
                + [_pcm_samples(400, 0)] * 22),
            busy=lambda: False, poll_s=0.01, log=logs.append)
        seg_bytes = max(2, int(gui_voice._RECORD_RATE
                               * gui_voice._BYTES_PER_SAMPLE * 0.01))
        self.assertTrue(listener._capture(seg_bytes))
        self.assertEqual(emitted, ["open the editor"])

        events = self.records()
        names = {r["event"] for r in events}
        for expected in ("listener_source", "capture_start", "capture_chunk",
                         "segment_capture", "segment_transcribed",
                         "voice_gate", "capture_end"):
            self.assertIn(expected, names, expected)
        seg_rec = next(r for r in events
                       if r["event"] == "segment_transcribed")
        self.assertEqual(seg_rec["data"]["transcript"], "open the editor")
        self.assertIn("duration_ms", seg_rec["data"])
        gate_recs = self.records_for("voice_gate", component="gui_voice")
        self.assertTrue(gate_recs)
        self.assertTrue(gate_recs[-1]["data"]["verdict"])
        decide_gate = self.records_for("decision", component="decide.voice_gate")
        self.assertTrue(decide_gate)
        self.assertEqual(decide_gate[-1]["data"]["extra"]["verdict"], True)
        self.assertEqual(decide_gate[-1]["data"]["answers"],
                         {"addressed_to_agent": 0.9,
                          "intent_complete": 0.8})

        # Listener start/stop lifecycle logs.
        session.listening_active = False
        lifecycle = gui_voice.GuiVoiceListener(
            session, lambda _t: None, stt=SimpleNamespace(
                transcribe=lambda _s: "", backend_label=lambda: "fake",
                model_name="fake"),
            source_factory=lambda: _FakeSource(), log=lambda _m: None)
        lifecycle.start()
        lifecycle.stop()
        self.assertTrue(self.records_for("listener_start",
                                         component="gui_voice"))
        self.assertTrue(self.records_for("listener_stop",
                                         component="gui_voice"))

        # Gate fail-open logs error and redacted detail, still allows text.
        failing_session = SimpleNamespace(
            config=SimpleNamespace(decider=_FailOpenDecider()))
        warnings = []
        allowed = gui_voice.gate_voice_transcript(
            failing_session, "open the editor", log=warnings.append)
        self.assertTrue(allowed)
        self.assertTrue(warnings)
        fail_rec = self.records_for("voice_gate", component="gui_voice")[-1]
        self.assertTrue(fail_rec["data"]["fail_open"])
        self.assertIsNotNone(fail_rec["data"]["error"])
        self.assertNotIn(secret, self.raw())
        self.assert_secret_absent(secret)
        self.assert_logs_clean(secret)


class _FakeSource:
    def __init__(self, chunks=None):
        self._chunks = chunks if chunks is not None else [_pcm_samples(400, 900)]
        self.error = None
        self.started = False
        self.closed = False

    def start(self):
        self.started = True
        return True

    def chunks(self):
        for chunk in self._chunks:
            yield chunk

    def close(self):
        self.closed = True


class TestDeciderLogging(_UiLogCase):
    def test_local_and_openai_compatible_decider_logging_and_bodies_off(self):
        self.configure()
        secret = "sk-decide-secret-fixture-1234567890"
        query_secret = "query-decide-token-1234567890"
        lu.remember_secret(secret)
        question = decide.Question(
            name="addressed_to_agent", kind="predicate",
            instructions="is this addressed?")
        local = decide.LocalDecider()
        answers = asyncio.run(local.decide(
            [question, decide.target(["a", "b"])],
            text="open the editor now", state={"screen": "editor"}))
        self.assertEqual(len(answers), 2)
        local_rec = self.records_for("decision", component="decide.local")
        self.assertTrue(local_rec)
        data = local_rec[-1]["data"]
        self.assertEqual(data["questions"][0]["name"], "addressed_to_agent")
        self.assertEqual(data["state"]["text"], "open the editor now")
        self.assertEqual(len(data["answers"]), 2)
        self.assertEqual(data["backend"], "local")
        self.assertIn("duration_ms", data)

        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {"choices": [{"message": {"content": json.dumps({
                "answers": {
                    "addressed_to_agent": {"probability": 0.9},
                    "intent_complete": {"probability": 0.8},
                }})}}]}

        dec = decide.OpenAICompatibleDecider(
            api_key=secret,
            base_url=f"https://api.example.com/v1?api_key={query_secret}#frag",
            model="decide-model", transport=transport)
        out = asyncio.run(dec.decide(
            [question, decide.intent_complete()],
            text="UNIQUE DECIDER TEXT", state={"k": "v"}))
        self.assertEqual(out[0].probability, 0.9)
        calls = self.records_for("model_call",
                                 component="decide.openai-compatible")
        self.assertTrue(calls)
        call = calls[-1]["data"]
        self.assertEqual(call["model"], "decide-model")
        self.assertEqual(call["backend"], "openai-compatible")
        self.assertIn("[redacted]", call["endpoint"])
        self.assertNotIn(query_secret, call["endpoint"])
        self.assertNotIn(secret, call["endpoint"])
        self.assertIn("messages", call["request"])
        self.assertIn("UNIQUE DECIDER TEXT",
                      json.dumps(call["request"]["messages"]))
        self.assertEqual(call["response"]["answers"][0]["name"],
                         "addressed_to_agent")
        self.assertEqual(call["response"]["predicate_probs"]
                         ["addressed_to_agent"], 0.9)
        self.assertIn("assistant_content",
                      call["response"])
        self.assertIn("JSON", captured["payload"]["messages"][0]["content"])
        self.assertEqual(call["extra"]["api_key"], "[redacted]")
        self.assertNotIn(secret, call["extra"]["api_key"])
        self.assertEqual(call["status"], "ok")
        self.assertIn("duration_ms", call)
        self.assert_secret_absent(secret, query_secret)
        self.assert_logs_clean(secret, query_secret)

        # Transport error logs redacted error and no key/header leak.
        def boom(_payload):
            raise RuntimeError(
                f"upstream Authorization: Bearer {secret} failed")

        failing = decide.OpenAICompatibleDecider(
            api_key=secret, base_url="https://api.example.com/v1",
            model="decide-model", transport=boom)
        with self.assertRaises(decide.DecisionError):
            asyncio.run(failing.decide([question], text="hello"))
        calls = self.records_for("model_call",
                                 component="decide.openai-compatible")
        self.assertEqual(calls[-1]["data"]["status"], "error")
        self.assertIn("[redacted]", calls[-1]["data"]["error"])
        self.assertNotIn("Authorization: Bearer " + secret, self.raw())
        self.assert_secret_absent(secret)

    def test_ollaya_logging_payload_parsed_and_validation_error(self):
        self.configure()
        secret = "sk-ollaya-secret-fixture-1234567890"
        state_secret = "UNIQUE_OLLAYA_STATE_SECRET_987654"
        raw_reply = json.dumps({
            "answers": {
                "addressed_to_agent": {
                    "type": "noul", "noul": 0.88, "confidence": 0.77},
                "target": {
                    "type": "choice", "choice": "a",
                    "probabilities": {"a": 0.6, "b": 0.4},
                    "confidence": 0.66},
                "risk": {
                    "type": "score", "score": 1,
                    "probabilities": {"0": 0.8, "1": 0.2}},
            },
            "usage": {"tokens": 12},
        })
        received = {}

        def transport(payload):
            received["payload"] = payload
            return raw_reply

        odec = OllayaDecider(
            model="laya:multilingual", base_url="http://127.0.0.1:11435",
            api_key=secret, transport=transport)
        out = asyncio.run(odec.decide(
            [decide.addressed_to_agent(), decide.target(["a", "b"]),
             decide.risk(3)],
            text="open the editor", state={"screen": "desktop"}))
        self.assertEqual(len(out), 3)
        calls = self.records_for("model_call", component="decide.ollaya")
        self.assertTrue(calls)
        call = calls[-1]["data"]
        self.assertEqual(call["model"], "laya:multilingual")
        self.assertEqual(call["backend"], "ollaya:laya:multilingual")
        self.assertIn("127.0.0.1:11435/api/decide", call["endpoint"])
        self.assertEqual(call["request"], received["payload"])
        self.assertIn("open the editor",
                      json.dumps(call["request"]["state"]))
        self.assertEqual(
            call["response"]["raw"], raw_reply)
        self.assertEqual(call["response"]["answers"][0]["name"],
                         "addressed_to_agent")
        self.assertEqual(call["response"]["predicate_probs"]
                         ["addressed_to_agent"], 0.88)
        self.assertEqual(call["response"]["probabilities"]["target"],
                         {"a": 0.6, "b": 0.4})
        self.assertEqual(call["response"]["confidence"]["target"], 0.66)
        self.assertEqual(call["usage"], {"tokens": 12})
        self.assertEqual(call["extra"]["api_key"], "[redacted]")
        self.assertEqual(call["status"], "ok")
        self.assertNotIn("Authorization", json.dumps(call))
        self.assert_secret_absent(secret)
        self.assert_logs_clean(secret)

        # Validation error: images rejected before transport; log generic only.
        calls_before = len(self.records_for("model_call",
                                            component="decide.ollaya"))
        with self.assertRaises(decide.DecisionError):
            asyncio.run(odec.decide(
                [decide.addressed_to_agent()],
                text=state_secret, state={"secret": state_secret},
                images=[object()]))
        calls = self.records_for("model_call", component="decide.ollaya")
        self.assertGreater(len(calls), calls_before)
        err_call = calls[-1]["data"]
        self.assertEqual(err_call["status"], "error")
        self.assertTrue(err_call["extra"]["validation_error"])
        self.assertIn("DecisionError", err_call["error"])
        self.assertNotIn(state_secret, json.dumps(err_call))
        self.assertNotIn(state_secret, self.raw())
        self.assert_secret_absent(secret)

    def test_bodies_off_omits_text_bodies_but_keeps_metadata(self):
        self.configure(log_bodies=False)
        gui_text = "UNIQUE_GUI_INSTRUCTION_BODY_123"
        gui_result = "UNIQUE_GUI_RESULT_BODY_456"
        with contextlib.redirect_stdout(io.StringIO()):
            gui._log_result(gui_text, gui_result)
        self.assertTrue(self.records_for("result", component="gui"))
        self.assertNotIn(gui_text, self.raw())
        self.assertNotIn(gui_result, self.raw())

        class _FakeModel:
            def transcribe(self, samples, language=None):
                return [SimpleNamespace(text="UNIQUE_VOICE_BODY_789")], None

        hi = gui_voice.VoiceTranscriber(
            model="tiny", model_factory=_FakeModel, backend="whisper")
        self.assertEqual(hi.transcribe(_pcm_samples(400, 900)),
                         "UNIQUE_VOICE_BODY_789")
        vrec = self.records_for("transcribe_end", component="gui_voice")[-1]
        self.assertNotIn("transcript", vrec["data"])
        self.assertEqual(vrec["data"]["transcript_chars"],
                         len("UNIQUE_VOICE_BODY_789"))
        self.assertNotIn("UNIQUE_VOICE_BODY_789", self.raw())

        local_text = "UNIQUE_LOCAL_DECIDE_BODY_321"
        local = decide.LocalDecider()
        asyncio.run(local.decide([decide.addressed_to_agent()],
                                 text=local_text))
        lrec = self.records_for("decision", component="decide.local")[-1]
        self.assertNotIn("state", lrec["data"])
        self.assertNotIn("questions", lrec["data"])
        self.assertIn("state_meta", lrec["data"])
        self.assertNotIn(local_text, self.raw())

        gate_text = "UNIQUE_GATE_BODY_654 open the editor"

        class _Gate:
            name = "gate"
            backend = "gate"
            addressed_threshold = 0.5

            def decide(self, questions, *, text="", state=None):
                return [
                    SimpleNamespace(name="addressed_to_agent", probability=0.9),
                    SimpleNamespace(name="intent_complete", probability=0.9),
                ]

        session = SimpleNamespace(config=SimpleNamespace(decider=_Gate()))
        self.assertTrue(gui_voice.gate_voice_transcript(session, gate_text))
        grec = self.records_for("decision", component="decide.voice_gate")[-1]
        self.assertNotIn("state", grec["data"])
        self.assertIn("probs", grec["data"]["extra"])
        self.assertNotIn(gate_text, self.raw())

        class _Provider:
            name = "openai-compatible"

            def run_instruction(self, text, input_mode="text"):
                return SessionResult(instruction=text,
                                     executed=["click x=1 y=2"])

        web_session = _FakeSession(
            provider=_Provider(), config=_FakeConfig())
        ctl = WebUiController(web_session)
        web_text = "UNIQUE_WEBUI_BODY_987"
        ok, err = ctl.submit(web_text)
        self.assertTrue(ok, err)
        deadline = time.time() + 3
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        ctl.close()
        self.assertNotIn(web_text, self.raw())
        started = self.records_for("turn_started", component="webui")
        self.assertTrue(started)
        self.assertNotIn("instruction", started[-1]["data"])
        self.assertEqual(started[-1]["data"]["instruction_chars"], len(web_text))

        # OpenAI-compatible request/response bodies follow the bodies switch.
        dec = decide.OpenAICompatibleDecider(
            api_key="sk-bodies-off-secret-1234567890",
            base_url="https://api.example.com/v1", model="m",
            transport=lambda payload: json.dumps({
                "answers": {"addressed_to_agent": {"probability": 0.5}}}))
        openai_answers = asyncio.run(dec.decide(
            [decide.addressed_to_agent()],
            text="UNIQUE_OPENAI_PROMPT_BODY"))
        self.assertEqual(openai_answers[0].probability, 0.5)
        call = self.records_for("model_call",
                                component="decide.openai-compatible")[-1]
        self.assertNotIn("request", call["data"])
        self.assertNotIn("response", call["data"])
        self.assertIn("request_meta", call["data"])
        self.assertIn("response_meta", call["data"])
        self.assertNotIn("UNIQUE_OPENAI_PROMPT_BODY", self.raw())

        # Ollaya payload/state bodies also omitted when bodies are off.
        odec = OllayaDecider(
            model="laya:multilingual", transport=lambda payload: json.dumps({
                "answers": {"addressed_to_agent": {"type": "noul",
                                                   "noul": 0.5}}}))
        ollaya_answers = asyncio.run(odec.decide(
            [decide.addressed_to_agent()],
            text="UNIQUE_OLLAYA_PROMPT_BODY"))
        self.assertEqual(ollaya_answers[0].probability, 0.5)
        ocall = self.records_for("model_call", component="decide.ollaya")[-1]
        self.assertNotIn("request", ocall["data"])
        self.assertNotIn("response", ocall["data"])
        self.assertIn("request_meta", ocall["data"])
        self.assertNotIn("UNIQUE_OLLAYA_PROMPT_BODY", self.raw())
        self.assert_logs_clean("sk-bodies-off-secret-1234567890")


if __name__ == "__main__":
    unittest.main()
