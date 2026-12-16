"""Unit tests for openskydive.logging_utils (stdlib unittest)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path

from openskydive import logging_utils as lu


class _EnvPatch:
    """Minimal patch.dict helper avoiding copying unrelated environment state."""

    def __init__(self, updates, remove=()):
        self.updates = updates
        self.remove = remove
        self._saved = {}

    def __enter__(self):
        for key in set(self.updates) | set(self.remove) | set(self._saved):
            if key not in self._saved:
                self._saved[key] = os.environ.get(key)
        for key in self.remove:
            os.environ.pop(key, None)
        os.environ.update(self.updates)
        return self

    def __exit__(self, exc_type, exc, tb):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class LoggingUtilsTests(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-log-test-")
        self.tmp = Path(self._tmp.name)
        self._saved_env = {}
        for key in (
            "OPENSKYDIVE_LOG_DIR",
            "XDG_STATE_HOME",
            "OPENSKYDIVE_LOG_BODIES",
            "HOME",
        ):
            self._saved_env[key] = os.environ.get(key)
        os.environ["OPENSKYDIVE_LOG_DIR"] = str(self.tmp / "env-logs")
        os.environ["HOME"] = str(self.tmp / "home")
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("OPENSKYDIVE_LOG_BODIES", None)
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

    # -- helpers ---------------------------------------------------------
    def configure(self, **kwargs):
        if "log_dir" not in kwargs:
            kwargs["log_dir"] = self.log_dir
        # Keep test output clean unless a test explicitly exercises console output.
        kwargs.setdefault("console_level", logging.CRITICAL)
        self.state = lu.configure_logging(**kwargs)
        return self.state

    def lines(self, path=None):
        path = Path(path or self.state.jsonl_path)
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def text(self, path=None):
        path = Path(path or self.state.text_path)
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def jsonl_raw(self, path=None):
        path = Path(path or self.state.jsonl_path)
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # -- configuration / lifecycle --------------------------------------
    def test_default_log_dir_resolution_does_not_create_dirs(self):
        with _EnvPatch(
            {"OPENSKYDIVE_LOG_DIR": str(self.tmp / "custom"), "XDG_STATE_HOME": str(self.tmp / "state")}
        ):
            self.assertEqual(lu.default_log_dir(), self.tmp / "custom")
            self.assertFalse((self.tmp / "custom").exists())
        with _EnvPatch(
            {"XDG_STATE_HOME": str(self.tmp / "state")},
            remove=("OPENSKYDIVE_LOG_DIR",),
        ):
            self.assertEqual(
                lu.default_log_dir(), self.tmp / "state" / "openskydive" / "logs"
            )
            self.assertFalse((self.tmp / "state").exists())
        with _EnvPatch({}, remove=("OPENSKYDIVE_LOG_DIR", "XDG_STATE_HOME")):
            os.environ["HOME"] = str(self.tmp / "home")
            self.assertEqual(
                lu.default_log_dir(),
                self.tmp / "home" / ".local" / "state" / "openskydive" / "logs",
            )
            self.assertFalse((self.tmp / "home").exists())

    def test_get_logger_does_not_create_files_before_configure(self):
        env_dir = self.tmp / "env-logs"
        logger = lu.get_logger("session")
        self.assertEqual(logger.name, "openskydive.session")
        self.assertFalse(env_dir.exists())
        self.assertFalse(self.tmp.joinpath("home").exists())
        self.assertIsNone(lu.get_logging_state())

    def test_configure_creates_private_files_and_envelope(self):
        state = self.configure()
        self.assertTrue(state.enabled)
        self.assertTrue(state.bodies)
        self.assertEqual(state.log_dir, self.log_dir)
        self.assertEqual(state.text_path, self.log_dir / "openskydive.log")
        self.assertEqual(state.jsonl_path, self.log_dir / "events.jsonl")
        self.assertTrue(state.text_path.exists())
        self.assertTrue(state.jsonl_path.exists())
        self.assertEqual(stat.S_IMODE(state.log_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(state.text_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(state.jsonl_path.stat().st_mode), 0o600)

        lu.log_event("config", "config_loaded", {"model": "demo", "count": 2}, session_id="s1")
        records = self.lines()
        self.assertEqual(len(records), 1)
        rec = records[0]
        for key in (
            "ts",
            "mono_ms",
            "seq",
            "level",
            "type",
            "event",
            "component",
            "pid",
            "thread",
            "session_id",
            "run_id",
            "turn_id",
            "instruction_id",
            "call_id",
            "step",
            "data",
        ):
            self.assertIn(key, rec)
        self.assertEqual(rec["level"], "INFO")
        self.assertEqual(rec["type"], "config")
        self.assertEqual(rec["event"], "config_loaded")
        self.assertEqual(rec["session_id"], "s1")
        self.assertEqual(rec["data"], {"model": "demo", "count": 2})
        self.assertIsInstance(rec["seq"], int)
        self.assertIsInstance(rec["mono_ms"], (int, float))
        self.assertTrue(rec["ts"].endswith("Z"))
        self.assertEqual(rec["pid"], os.getpid())

        text = self.text()
        text_lines = text.splitlines()
        self.assertEqual(len(text_lines), 1)
        self.assertIn("INFO", text_lines[0])
        self.assertIn("config_loaded", text_lines[0])
        self.assertIn("model=demo", text_lines[0])
        self.assertIn("Z ", text_lines[0])
        # No propagation to root.
        self.assertFalse(logging.getLogger("openskydive").propagate)

    def test_configure_default_dir_uses_env(self):
        env_dir = self.tmp / "env-logs"
        state = lu.configure_logging()
        self.state = state
        self.assertEqual(state.log_dir, env_dir)
        self.assertTrue(state.enabled)
        self.assertTrue((env_dir / "openskydive.log").exists())
        self.assertTrue((env_dir / "events.jsonl").exists())

    def test_configure_is_idempotent_same_call(self):
        state1 = self.configure()
        parent = logging.getLogger("openskydive")
        handlers1 = list(parent.handlers)
        state2 = self.configure()
        self.assertEqual(state1.log_dir, state2.log_dir)
        self.assertEqual(state1.bodies, state2.bodies)
        self.assertEqual(list(parent.handlers), handlers1)
        self.assertEqual(len(parent.handlers), 3)
        lu.log_event("ui", "once")
        self.assertEqual(len(self.lines()), 1)

    def test_reconfigure_closes_old_handlers_and_replaces_files(self):
        self.configure()
        parent = logging.getLogger("openskydive")
        old_text = next(h for h in parent.handlers if h.name == "openskydive-text")
        old_json = next(h for h in parent.handlers if h.name == "openskydive-jsonl")
        lu.log_event("lifecycle", "first")
        self.assertEqual(len(self.lines()), 1)

        dir2 = self.tmp / "logs2"
        state2 = self.configure(log_dir=dir2)
        self.assertEqual(state2.log_dir, dir2)
        self.assertTrue(old_text.stream is None or old_text.stream.closed)
        self.assertTrue(old_json.stream is None or old_json.stream.closed)
        new_handlers = list(parent.handlers)
        self.assertNotIn(old_text, new_handlers)
        self.assertNotIn(old_json, new_handlers)
        self.assertEqual(len(new_handlers), 3)
        lu.log_event("lifecycle", "second")
        self.assertEqual(len(self.lines(state2.jsonl_path)), 1)
        self.assertEqual(len(self.lines(self.log_dir / "events.jsonl")), 1)

    def test_rotation_creates_backups_with_valid_records(self):
        state = self.configure(max_bytes=700, backups=2)
        for i in range(25):
            lu.log_event("ui", f"rotate_{i}", {"payload": "x" * 100, "i": i})
        files = sorted(self.log_dir.glob("events.jsonl*"))
        self.assertGreaterEqual(len(files), 2, "expected rotation backup files")
        self.assertTrue((self.log_dir / "events.jsonl.1").exists())
        all_records = []
        for path in files:
            raw = path.read_text(encoding="utf-8")
            for line in raw.splitlines():
                if line.strip():
                    all_records.append(json.loads(line))
        self.assertGreaterEqual(len(all_records), 1)
        # Rotated-out records still parse; the newest file should hold the latest record.
        newest = self.lines()
        self.assertTrue(newest)
        self.assertEqual(newest[-1]["event"], "rotate_24")
        self.assertEqual(stat.S_IMODE(state.jsonl_path.stat().st_mode), 0o600)
        # Text log also honors rotation.
        text_files = sorted(self.log_dir.glob("openskydive.log*"))
        self.assertTrue(any(p.name != "openskydive.log" for p in text_files))

    def test_unwritable_log_dir_warns_once_and_marks_disabled(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            state = lu.configure_logging(log_dir=blocker / "logs")
        self.assertFalse(state.enabled)
        stderr = err.getvalue()
        self.assertEqual(stderr.count("warning"), 1)
        self.assertIn("disabled", stderr.lower())
        # Logging calls still never crash, and idempotent retry stays quiet.
        with contextlib.redirect_stderr(err):
            lu.log_event("error", "still_safe", {"x": 1})
            lu.configure_logging(log_dir=blocker / "logs")
        self.assertEqual(err.getvalue().count("warning"), 1)

    def test_console_mirrors_only_warnings_and_errors(self):
        self.configure(console_level="WARNING")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            lu.log_event("ui", "debug_info", level=logging.DEBUG)
            lu.log_event("ui", "plain_info", level=logging.INFO)
            self.assertEqual(err.getvalue(), "")
            lu.log_event("guard", "careful", {"n": 1}, level=logging.WARNING)
            warning_out = err.getvalue()
            self.assertIn("WARNING", warning_out)
            self.assertIn("careful", warning_out)
            lu.log_event("action", "broken", level=logging.ERROR)
            error_out = err.getvalue()[len(warning_out):]
            self.assertIn("ERROR", error_out)
            self.assertIn("broken", error_out)

    # -- bodies / redaction / binary sanitization ------------------------
    def test_log_model_call_bodies_enabled_and_metadata(self):
        self.configure(log_bodies=True)
        prompt = "UNIQUE_PROMPT_TEXT say hello"
        reply = "UNIQUE_REPLY_TEXT hello there"
        secret = "sk-testmodelcallsecret123456"
        request = {
            "model": "demo",
            "messages": [
                {"role": "system", "content": "be helpful"},
                {"role": "user", "content": f"{prompt} {secret}"},
            ],
            "api_key": secret,
            "headers": {"Authorization": f"Bearer {secret}"},
        }
        response = {
            "choices": [{"message": {"role": "assistant", "content": reply}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        lu.log_model_call(
            "session",
            model="demo",
            backend="ollama",
            endpoint=f"http://localhost:11434/v1?api_key={secret}",
            request=request,
            response=response,
            duration_ms=42.5,
            status="ok",
            call_id="call-1",
            session_id="sess-1",
        )
        records = self.lines()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["type"], "model_call")
        self.assertEqual(rec["event"], "model_call")
        self.assertEqual(rec["component"], "session")
        self.assertEqual(rec["level"], "INFO")
        self.assertEqual(rec["call_id"], "call-1")
        self.assertEqual(rec["session_id"], "sess-1")
        data = rec["data"]
        self.assertEqual(data["model"], "demo")
        self.assertEqual(data["backend"], "ollama")
        self.assertEqual(data["duration_ms"], 42.5)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["usage"], {"prompt_tokens": 5, "completion_tokens": 3})
        self.assertIn("request", data)
        self.assertIn("response", data)
        self.assertIn(prompt, data["request"]["messages"][1]["content"])
        self.assertIn(reply, data["response"]["choices"][0]["message"]["content"])
        self.assertEqual(data["request"]["api_key"], "[redacted]")
        self.assertEqual(data["request"]["headers"]["Authorization"], "[redacted]")
        self.assertEqual(data["request_meta"]["roles"], ["system", "user"])
        self.assertEqual(data["request_meta"]["message_count"], 2)
        self.assertEqual(data["response_meta"]["type"], "dict")
        self.assertNotIn(secret, self.jsonl_raw())
        self.assertNotIn(secret, self.text())
        self.assertIn("[redacted]", data["endpoint"])
        # Human line is concise: bodies are not duplicated into the text log.
        human = self.text()
        self.assertIn("model_call", human)
        self.assertIn("model=demo", human)
        self.assertIn("duration_ms=42.5", human)
        self.assertNotIn(prompt, human)
        self.assertNotIn(reply, human)

    def test_log_model_call_bodies_disabled_keeps_metadata_and_errors(self):
        state = self.configure(log_bodies=False)
        self.assertFalse(state.bodies)
        self.assertFalse(lu.bodies_enabled())
        secret = "sk-bodydisabledsecret12345"
        request = {
            "messages": [{"role": "user", "content": f"SECRET_PROMPT {secret}"}],
            "api_key": secret,
        }
        response = {"content": "SECRET_REPLY"}
        lu.log_model_call(
            "decider",
            model="m",
            backend="b",
            endpoint="https://example.invalid/v1",
            request=request,
            response=response,
            duration_ms=12,
            status="error",
            error=ValueError(f"boom {secret}"),
            extra={"attempt": 1},
            call_id="call-2",
        )
        rec = self.lines()[0]
        data = rec["data"]
        self.assertEqual(rec["level"], "ERROR")
        self.assertNotIn("request", data)
        self.assertNotIn("response", data)
        self.assertEqual(data["request_meta"]["roles"], ["user"])
        self.assertEqual(data["request_meta"]["message_count"], 1)
        self.assertGreater(data["request_meta"]["message_chars"][0], 0)
        self.assertEqual(data["response_meta"]["type"], "dict")
        self.assertEqual(data["duration_ms"], 12)
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["extra"], {"attempt": 1})
        self.assertIn("[redacted]", data["error"])
        self.assertNotIn(secret, self.jsonl_raw())
        self.assertNotIn("SECRET_PROMPT", self.jsonl_raw())
        self.assertNotIn("SECRET_REPLY", self.jsonl_raw())
        self.assertEqual(rec["call_id"], "call-2")

        # Runtime toggle works and persists in state.
        self.assertTrue(lu.set_bodies_enabled(True))
        self.assertTrue(lu.bodies_enabled())
        lu.log_model_call("decider", request="NEW_PROMPT", response="NEW_REPLY")
        rec2 = self.lines()[1]
        self.assertEqual(rec2["data"]["request"], "NEW_PROMPT")
        self.assertEqual(rec2["data"]["response"], "NEW_REPLY")
        self.assertFalse(lu.set_bodies_enabled(False))
        self.assertFalse(lu.bodies_enabled())

    def test_bodies_env_and_argv_defaults(self):
        with _EnvPatch({"OPENSKYDIVE_LOG_BODIES": "0"}):
            state = lu.configure_logging(log_dir=self.log_dir, argv=[])
        self.state = state
        self.assertFalse(state.bodies)
        lu.shutdown_logging()
        with _EnvPatch({"OPENSKYDIVE_LOG_BODIES": "0"}):
            state = lu.configure_logging(log_dir=self.log_dir, log_bodies=True, argv=[])
        self.state = state
        self.assertTrue(state.bodies)
        lu.shutdown_logging()
        state = lu.configure_logging(
            log_dir=self.log_dir, argv=["prog", "--no-log-bodies"]
        )
        self.state = state
        self.assertFalse(state.bodies)
        self.assertTrue(lu.bodies_enabled() is False)

        # Default env (unset) captures bodies in development.
        lu.shutdown_logging()
        state = lu.configure_logging(log_dir=self.log_dir)
        self.state = state
        self.assertTrue(state.bodies)

    def test_log_decision_bodies_and_metadata(self):
        self.configure(log_bodies=True)
        lu.log_decision(
            "verifier",
            questions=["is the sky blue?"],
            state={"target": {"name": "button", "bounds": [1, 2, 3, 4]}},
            answers=["yes"],
            probability=0.91,
            reason="looks correct",
            duration_ms=3.2,
            backend="local",
            model="v1",
            status="ok",
            session_id="sess-d",
        )
        rec = self.lines()[0]
        self.assertEqual(rec["type"], "decision")
        self.assertEqual(rec["component"], "verifier")
        self.assertEqual(rec["session_id"], "sess-d")
        data = rec["data"]
        self.assertEqual(data["questions"], ["is the sky blue?"])
        self.assertEqual(data["state"]["target"]["name"], "button")
        self.assertEqual(data["answers"], ["yes"])
        self.assertAlmostEqual(data["probability"], 0.91)
        self.assertEqual(data["reason"], "looks correct")
        self.assertEqual(data["duration_ms"], 3.2)
        self.assertEqual(data["backend"], "local")
        self.assertEqual(data["model"], "v1")

    def test_log_decision_bodies_disabled_omits_content(self):
        self.configure(log_bodies=False)
        lu.log_decision(
            "decider",
            questions="SECRET_QUESTION",
            state={"large": "SECRET_STATE"},
            answers="SECRET_ANSWER",
            probability=0.2,
            reason="not sure",
            duration_ms=1.0,
            status="ok",
        )
        rec = self.lines()[0]
        data = rec["data"]
        for key in ("questions", "state", "answers"):
            self.assertNotIn(key, data)
        self.assertIn("questions_meta", data)
        self.assertIn("state_meta", data)
        self.assertIn("answers_meta", data)
        self.assertEqual(data["probability"], 0.2)
        self.assertEqual(data["reason"], "not sure")
        raw = self.jsonl_raw()
        self.assertNotIn("SECRET_QUESTION", raw)
        self.assertNotIn("SECRET_STATE", raw)
        self.assertNotIn("SECRET_ANSWER", raw)

    def test_sanitize_sensitive_keys_nested_lists_and_secrets(self):
        remembered = "remembered-" + uuid.uuid4().hex
        env_secret = "envsecret-" + uuid.uuid4().hex
        lu.remember_secret(remembered)
        with _EnvPatch({"OPENSKYDIVE_TEST_API_KEY": env_secret}):
            payload = {
                "authorization": "Bearer abc",
                "Authorization": "Basic def",
                "api_key": "plain-key",
                "x-api-key": "xkey",
                "x-goog-api-key": "gkey",
                "client_secret": "csecret",
                "password": "pw",
                "passwd": "pw2",
                "passphrase": "pw3",
                "cookie": "a=b",
                "refresh_token": "rtok",
                "access_token": "atok",
                "nested": [
                    {"secret": remembered, "text": f"hello {remembered} and {env_secret}"},
                    {"password": {"deep": "nested"}},
                ],
                "text": f"token={help} sk-abcdefghijklmnop API=f; {remembered} {env_secret}",
                "misc": {"safe": "keep", "apiKey": "camel", "total_tokens": 42},
            }
            sanitized = lu.sanitize_payload(payload)
        self.assertEqual(sanitized["authorization"], "[redacted]")
        self.assertEqual(sanitized["Authorization"], "[redacted]")
        self.assertEqual(sanitized["api_key"], "[redacted]")
        self.assertEqual(sanitized["x-api-key"], "[redacted]")
        self.assertEqual(sanitized["x-goog-api-key"], "[redacted]")
        self.assertEqual(sanitized["client_secret"], "[redacted]")
        self.assertEqual(sanitized["password"], "[redacted]")
        self.assertEqual(sanitized["passwd"], "[redacted]")
        self.assertEqual(sanitized["passphrase"], "[redacted]")
        self.assertEqual(sanitized["cookie"], "[redacted]")
        self.assertEqual(sanitized["refresh_token"], "[redacted]")
        self.assertEqual(sanitized["access_token"], "[redacted]")
        self.assertEqual(sanitized["nested"][0]["secret"], "[redacted]")
        self.assertEqual(sanitized["nested"][1]["password"], "[redacted]")
        self.assertEqual(sanitized["misc"]["apiKey"], "[redacted]")
        self.assertEqual(sanitized["misc"]["total_tokens"], 42)
        self.assertEqual(sanitized["misc"]["safe"], "keep")
        blob = json.dumps(sanitized)
        self.assertNotIn(remembered, blob)
        self.assertNotIn(env_secret, blob)
        self.assertNotIn("sk-abcdefghijklmnop", blob)
        self.assertNotIn("Bearer abc", blob)
        self.assertIn("[redacted]", sanitized["nested"][0]["text"])

    def test_binary_data_urls_audio_and_bytes_replaced_with_metadata(self):
        self.configure()
        png = b"fake-png-bytes-0123456789"
        wav = b"fake-wav-bytes-abcdef"
        png_b64 = base64.b64encode(png).decode("ascii")
        wav_b64 = base64.b64encode(wav).decode("ascii")
        data = {
            "image_url": {"url": f"data:image/png;base64,{png_b64}"},
            "content": [
                {"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}},
                {"type": "text", "text": "normal text"},
            ],
            "b64_json": png_b64,
            "raw_bytes": b"\x00\x01\x02secret-bytes",
            "embedded": f"before data:image/jpeg;base64,{png_b64} after",
        }
        lu.log_event("http", "capture", data)
        raw = self.jsonl_raw()
        self.assertNotIn(png_b64, raw)
        self.assertNotIn(wav_b64, raw)
        self.assertNotIn("base64,", raw)
        self.assertNotIn("secret-bytes", raw)
        rec = self.lines()[0]["data"]
        expected_png = {
            "omitted": True,
            "mime": "image/png",
            "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
        }
        self.assertEqual(rec["image_url"]["url"], expected_png)
        audio = rec["content"][0]["input_audio"]["data"]
        self.assertEqual(audio["omitted"], True)
        self.assertEqual(audio["mime"], "audio/wav")
        self.assertEqual(audio["bytes"], len(wav))
        self.assertEqual(audio["sha256"], hashlib.sha256(wav).hexdigest())
        self.assertEqual(rec["content"][1]["text"], "normal text")
        self.assertEqual(rec["b64_json"]["omitted"], True)
        self.assertEqual(rec["b64_json"]["bytes"], len(png))
        self.assertEqual(rec["raw_bytes"]["omitted"], True)
        self.assertEqual(rec["raw_bytes"]["bytes"], len(b"\x00\x01\x02secret-bytes"))
        self.assertEqual(
            rec["raw_bytes"]["sha256"], hashlib.sha256(b"\x00\x01\x02secret-bytes").hexdigest()
        )
        self.assertIn("omitted binary mime=image/jpeg", rec["embedded"])
        self.assertIn("normal text", self.jsonl_raw())

    def test_large_string_redaction_beyond_64k_keeps_full_text(self):
        secret = "longbody-" + uuid.uuid4().hex
        lu.remember_secret(secret)
        raw_text = "A" * 70000 + f" {secret} " + "B" * 500
        self.assertGreater(len(raw_text), lu.MAX_SCAN)
        state = self.configure(log_bodies=True)
        self.assertTrue(state.bodies)
        lu.log_model_call("session", request=raw_text, response=raw_text)
        raw_jsonl = self.jsonl_raw()
        self.assertNotIn(secret, raw_jsonl)
        rec = self.lines()[0]
        cleaned = rec["data"]["request"]
        self.assertEqual(cleaned.count("A"), 70000)
        self.assertTrue(cleaned.endswith("B" * 500))
        self.assertIn("[redacted]", cleaned)
        self.assertGreater(len(cleaned), lu.MAX_SCAN)
        # Direct helper also preserves content cleanly.
        cleaned_direct = lu.redact(raw_text)
        self.assertNotIn(secret, cleaned_direct)
        self.assertTrue(cleaned_direct.endswith("B" * 500))

    def test_log_exception_traceback_and_redaction(self):
        self.configure()
        secret = "excsecret-" + uuid.uuid4().hex
        lu.remember_secret(secret)

        def explode():
            raise ValueError(f"failed with {secret} sk-exceptionkey123456")

        try:
            explode()
        except ValueError as exc:
            lu.log_exception(
                "session",
                exc,
                event="boom",
                detail="extra-context",
                session_id="sess-exc",
            )
        records = self.lines()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["type"], "error")
        self.assertEqual(rec["level"], "ERROR")
        self.assertEqual(rec["event"], "boom")
        self.assertEqual(rec["component"], "session")
        self.assertEqual(rec["session_id"], "sess-exc")
        data = rec["data"]
        self.assertEqual(data["exception_type"], "ValueError")
        self.assertIn("Traceback (most recent call last)", data["traceback"])
        self.assertIn("ValueError", data["traceback"])
        self.assertEqual(data["detail"], "extra-context")
        raw = self.jsonl_raw()
        self.assertNotIn(secret, raw)
        self.assertNotIn("sk-exceptionkey123456", raw)
        self.assertNotIn(secret, self.text())
        self.assertIn("[redacted]", data["message"])

    # -- context / ids / serialization / concurrency ---------------------
    def test_context_manager_ids_and_nesting(self):
        self.configure()
        lu.log_event("ui", "outside")
        with lu.log_context(
            session_id="sess-1", run_id="run-1", call_id="call-ctx", custom_id="c1"
        ) as ctx:
            self.assertEqual(ctx["session_id"], "sess-1")
            lu.log_event("ui", "inside")
            with lu.log_context(turn_id="turn-2", step=3):
                lu.log_event("ui", "nested", session_id="override-sess")
        lu.log_event("ui", "after")
        records = self.lines()
        self.assertEqual([r["event"] for r in records], ["outside", "inside", "nested", "after"])
        outside, inside, nested, after = records
        self.assertIsNone(outside["session_id"])
        self.assertEqual(inside["session_id"], "sess-1")
        self.assertEqual(inside["run_id"], "run-1")
        self.assertEqual(inside["call_id"], "call-ctx")
        self.assertEqual(inside["custom_id"], "c1")
        self.assertIsNone(inside["turn_id"])
        self.assertEqual(nested["session_id"], "override-sess")
        self.assertEqual(nested["turn_id"], "turn-2")
        self.assertEqual(nested["step"], 3)
        self.assertEqual(nested["run_id"], "run-1")
        self.assertEqual(nested["call_id"], "call-ctx")
        self.assertIsNone(after["session_id"])
        self.assertIsNone(after["turn_id"])

    def test_context_snapshot_for_threads_and_asyncio_task_inheritance(self):
        self.configure()
        with lu.log_context(session_id="sess-th", instruction_id="instr-1"):
            snapshot = lu.snapshot_context()
            self.assertEqual(snapshot["session_id"], "sess-th")

            records_events = []

            def worker():
                with lu.log_context(**snapshot):
                    lu.log_event("ui", "worker_with_snapshot")
                    records_events.append("snap")
                lu.log_event("ui", "worker_without_snapshot")
                records_events.append("plain")

            t = threading.Thread(target=worker)
            t.start()
            t.join()

            async def coro():
                lu.log_event("ui", "async_child")
                await asyncio.to_thread(lambda: lu.log_event("ui", "async_thread"))

            asyncio.run(coro())
        by_event = {r["event"]: r for r in self.lines()}
        self.assertEqual(by_event["worker_with_snapshot"]["session_id"], "sess-th")
        self.assertEqual(by_event["worker_with_snapshot"]["instruction_id"], "instr-1")
        self.assertIsNone(by_event["worker_without_snapshot"]["session_id"])
        self.assertEqual(by_event["async_child"]["session_id"], "sess-th")
        # asyncio.to_thread copies contextvars in modern Python.
        self.assertEqual(by_event["async_thread"]["session_id"], "sess-th")

    def test_new_call_id_and_model_call_default_call_id(self):
        self.configure()
        ids = {lu.new_call_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        lu.log_model_call("session", request="a", response="b")
        rec = self.lines()[0]
        self.assertEqual(rec["type"], "model_call")
        self.assertTrue(rec["call_id"])
        with lu.log_context(call_id="ctx-call"):
            lu.log_model_call("session", request="a", response="b")
        self.assertEqual(self.lines()[1]["call_id"], "ctx-call")

    def test_seq_increments_and_non_json_values_are_safe(self):
        self.configure()

        class Weird:
            def __repr__(self):
                return "W" * 5000

        circular: list = []
        circular.append(circular)
        payload = {
            "obj": Weird(),
            "set": {"b", "a"},
            "path": Path("/tmp/some/file"),
            "nan": float("nan"),
            "inf": float("inf"),
            "circular": circular,
            "bytes": b"\x00\x01",
        }
        lu.log_event("ui", "weird", payload)
        lu.log_event("ui", "list_top_level", ["x", "y"])
        lu.log_event("ui", "normal", {"ok": True})
        records = self.lines()
        self.assertEqual(len(records), 3)
        seqs = [r["seq"] for r in records]
        self.assertEqual(seqs, sorted(seqs))
        self.assertLess(seqs[0], seqs[1])
        self.assertLess(seqs[1], seqs[2])
        weird = records[0]["data"]
        self.assertIsInstance(weird["obj"], str)
        self.assertLessEqual(len(weird["obj"]), 1100)
        self.assertIsInstance(weird["set"], list)
        self.assertEqual(sorted(weird["set"]), ["a", "b"])
        self.assertEqual(weird["path"], "/tmp/some/file")
        self.assertEqual(weird["nan"], "nan")
        self.assertEqual(weird["inf"], "inf")
        self.assertEqual(weird["circular"], ["[circular]"])
        self.assertEqual(weird["bytes"]["omitted"], True)
        self.assertEqual(records[1]["data"], {"value": ["x", "y"]})
        self.assertEqual(records[2]["data"], {"ok": True})

    def test_concurrent_threads_write_valid_jsonl_with_unique_ordered_seq(self):
        self.configure(max_bytes=None, backups=None)
        n_threads = 6
        per_thread = 25
        barrier = threading.Barrier(n_threads)

        def worker(idx):
            barrier.wait()
            with lu.log_context(session_id=f"sess-{idx}"):
                for j in range(per_thread):
                    lu.log_event(
                        "ui",
                        f"t{idx}-{j}",
                        {"thread": idx, "j": j, "payload": "p" * 40},
                    )

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(n_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        raw = self.jsonl_raw()
        lines = raw.splitlines()
        self.assertEqual(len(lines), n_threads * per_thread)
        records = [json.loads(line) for line in lines]
        seqs = [r["seq"] for r in records]
        self.assertEqual(len(set(seqs)), len(records))
        self.assertEqual(seqs, sorted(seqs))
        events = {r["event"] for r in records}
        self.assertEqual(
            events, {f"t{i}-{j}" for i in range(n_threads) for j in range(per_thread)}
        )
        for rec in records:
            idx = rec["data"]["thread"]
            self.assertEqual(rec["session_id"], f"sess-{idx}")
        # Each event produced exactly one concise human line.
        self.assertEqual(len(self.text().splitlines()), n_threads * per_thread)

    def test_standard_logger_writes_both_files_without_root_propagation(self):
        self.configure()
        secret = "sk-standardlogger123456"
        root_records = []

        class Capture(logging.Handler):
            def emit(self, record):
                root_records.append(record)

        capture = Capture()
        logging.getLogger().addHandler(capture)
        try:
            logger = lu.get_logger("session")
            logger.warning("hello %s", secret)
        finally:
            logging.getLogger().removeHandler(capture)
        self.assertEqual(root_records, [])
        records = self.lines()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["type"], "log")
        self.assertEqual(rec["event"], "message")
        self.assertEqual(rec["component"], "session")
        self.assertEqual(rec["level"], "WARNING")
        self.assertIn("hello", rec["data"]["message"])
        self.assertNotIn(secret, self.jsonl_raw())
        self.assertIn("[redacted]", rec["data"]["message"])
        human = self.text()
        self.assertIn("WARNING", human)
        self.assertIn("hello", human)
        self.assertNotIn(secret, human)

    def test_runtime_write_error_swallowed_and_warned_once(self):
        self.configure(console_level=logging.CRITICAL)
        parent = logging.getLogger("openskydive")
        text_handler = next(h for h in parent.handlers if h.name == "openskydive-text")

        class BrokenStream:
            def write(self, data):
                raise OSError("disk full")

            def flush(self):
                raise OSError("disk full")

            def close(self):
                pass

        original_stream = text_handler.stream
        text_handler.stream = BrokenStream()
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                lu.log_event("ui", "first_after_failure")
                lu.log_event("ui", "second_after_failure")
        finally:
            text_handler.stream = original_stream
        self.assertEqual(err.getvalue().count("warning"), 1)
        self.assertIn("write failed", err.getvalue())
        # JSONL handler is independent and still received valid records.
        events = [r["event"] for r in self.lines()]
        self.assertEqual(events, ["first_after_failure", "second_after_failure"])

    def test_shutdown_is_idempotent_and_reconfigure_after_shutdown(self):
        self.configure()
        lu.log_event("lifecycle", "before_shutdown")
        lu.shutdown_logging()
        lu.shutdown_logging()
        # Logging after shutdown is harmless (no active handlers).
        lu.log_event("lifecycle", "after_shutdown")
        self.assertEqual([r["event"] for r in self.lines()], ["before_shutdown"])
        # Same configuration can be configured again after shutdown.
        state = self.configure()
        self.assertTrue(state.enabled)
        lu.log_event("lifecycle", "after_reconfigure")
        events = [r["event"] for r in self.lines()]
        self.assertEqual(events, ["before_shutdown", "after_reconfigure"])

    # -- exception hooks -------------------------------------------------
    def test_install_exception_hooks_chains_and_is_safe(self):
        self.configure()
        orig_sys = sys.excepthook
        orig_threading = threading.excepthook
        sys_calls = []
        thread_calls = []

        def prev_sys(exc_type, exc_value, exc_tb):
            sys_calls.append((exc_type, str(exc_value), exc_tb))

        def prev_threading(args):
            thread_calls.append(args)

        try:
            sys.excepthook = prev_sys
            threading.excepthook = prev_threading
            lu.install_exception_hooks()
            self.assertIsNot(sys.excepthook, prev_sys)
            self.assertIsNot(threading.excepthook, prev_threading)
            hook = sys.excepthook
            thread_hook = threading.excepthook

            # Idempotent install must not re-wrap or double-call previous hooks.
            lu.install_exception_hooks()
            self.assertIs(sys.excepthook, hook)
            self.assertIs(threading.excepthook, thread_hook)

            err = ValueError("uncaught boom sk-hooksecret1234567")
            sys.excepthook(ValueError, err, None)
            self.assertEqual(len(sys_calls), 1)
            self.assertEqual(sys_calls[0][0], ValueError)
            self.assertIn("uncaught boom", sys_calls[0][1])

            args = types.SimpleNamespace(
                exc_type=RuntimeError,
                exc_value=RuntimeError("thread boom"),
                exc_traceback=None,
                thread=threading.current_thread(),
            )
            threading.excepthook(args)
            self.assertEqual(len(thread_calls), 1)
            self.assertIs(thread_calls[0], args)

            # A previous hook that raises must not escape or break logging.
            prev_error = RuntimeError("prev hook failed")

            def raising_prev(exc_type, exc_value, exc_tb):
                raise prev_error

            # Reinstall with a fresh raising previous hook after removing marker.
            saved_hook = sys.excepthook
            sys.excepthook = raising_prev
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    lu.install_exception_hooks()
                    # Call should be safe (no exception escapes).
                    sys.excepthook(ValueError, ValueError("safe"), None)
            finally:
                sys.excepthook = saved_hook

            records = self.lines()
            events = [r["event"] for r in records]
            self.assertIn("uncaught_exception", events)
            self.assertIn("uncaught_thread_exception", events)
            self.assertTrue(all(r["type"] == "error" for r in records))
            raw = self.jsonl_raw()
            self.assertNotIn("sk-hooksecret1234567", raw)
            self.assertIn("[redacted]", raw)
        finally:
            sys.excepthook = orig_sys
            threading.excepthook = orig_threading


if __name__ == "__main__":
    unittest.main()
