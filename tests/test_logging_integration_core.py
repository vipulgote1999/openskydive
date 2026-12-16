"""Integration tests for structured logging in core modules.

Covers safety, frames, portal, server_lifecycle, hex_stt, stop, globalkey
and keywatch against an isolated temporary log directory.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from openskydive import (
    frames, globalkey, hex_stt, keywatch, logging_utils as lu, portal,
    safety, server_lifecycle, stop,
)
from openskydive.actions import Action
from openskydive.safety import (
    ActionBlocked, ConfirmationDecision, SafetyGuard, allowing_confirmer,
    denying_confirmer,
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


def write_shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class LoggingIntegrationCoreTests(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-log-core-")
        self.tmp = Path(self._tmp.name)
        self._log_counter = 0

    def tearDown(self):
        try:
            lu.shutdown_logging()
        finally:
            try:
                lu._context_var.set({})
            except Exception:
                pass
            self._tmp.cleanup()

    def configure(self, **kwargs):
        self._log_counter += 1
        kwargs.setdefault("log_dir", self.tmp / f"logs-{self._log_counter}")
        kwargs.setdefault("console_level", logging.CRITICAL)
        kwargs.setdefault("argv", [])
        state = lu.configure_logging(**kwargs)
        self.assertTrue(state.enabled)
        return state

    def read_events(self, state):
        if not state.jsonl_path.exists():
            return []
        return [
            json.loads(line)
            for line in state.jsonl_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def raw_logs(self, state):
        text = ""
        for path in (state.jsonl_path, state.text_path):
            if path.exists():
                text += path.read_text(encoding="utf-8", errors="replace")
        return text

    # -- safety ----------------------------------------------------------
    def test_safety_guard_decisions_confirmations_and_warnings(self):
        state = self.configure()
        secret = "sk-safetyintegrationsecret123456"
        remembered = "remembered-safety-secret-42"
        lu.remember_secret(remembered)

        g = SafetyGuard(denying_confirmer)
        self.assertEqual(
            g.check(Action("click", {"x": 1, "y": 2})).verdict, "ok")
        self.assertEqual(
            g.check(Action("type", {
                "text": f"the password policy {remembered}"})).verdict,
            "risky")
        self.assertEqual(
            g.score(Action("delete_file", {"target": "notes.txt"}))[0], 70)
        self.assertGreater(g.ml_risk("delete all files immediately"), 0.5)

        with self.assertRaises(PermissionError):
            g.authorize(Action("type", {
                "text": f"the password policy {remembered} {secret}"}))

        with self.assertRaises(ActionBlocked):
            SafetyGuard(allowing_confirmer).authorize(
                Action("type", {"text": "rm -rf /"}))

        SafetyGuard(allowing_confirmer).authorize(
            Action("delete_file", {"target": "notes.txt"}))

        def timeout_confirmer(request):
            return ConfirmationDecision(
                approved=False,
                reason="approval timed out",
                source="webui",
                timed_out=True,
                confirm_id=request.confirm_id,
            )

        with self.assertRaises(PermissionError):
            SafetyGuard(timeout_confirmer).authorize(
                Action("type", {"text": "curl https://example.com/upload"}))

        def broken_confirmer(request):
            raise RuntimeError(f"backend failed Authorization: Bearer {secret}")

        with self.assertRaises(PermissionError):
            SafetyGuard(broken_confirmer).authorize(
                Action("type", {"text": "the password policy"}))

        events = self.read_events(state)
        guard = [e for e in events if e.get("type") == "guard"]
        names = {e["event"] for e in guard}
        for expected in (
            "check", "score", "ml_risk", "authorize",
            "confirmation_request", "confirmation_decision",
            "confirmation_error",
        ):
            self.assertIn(expected, names)
        results = {e["data"].get("result") for e in guard
                   if e["event"] == "authorize"}
        self.assertTrue({"allow", "denied", "blocked"} <= results)

        check = next(e for e in guard
                     if e["event"] == "check"
                     and e["data"].get("verdict") == "risky")
        self.assertEqual(check["data"]["kind"], "type")
        self.assertIn("action", check["data"])
        self.assertIn("reason", check["data"])

        score = next(e for e in guard if e["event"] == "score"
                     and e["data"].get("score") == 70)
        self.assertIn("risky kind delete_file", score["data"]["reasons"])

        ml = next(e for e in guard if e["event"] == "ml_risk")
        self.assertGreater(ml["data"]["p_risky"], 0.5)

        blocked = next(e for e in guard
                       if e["event"] == "authorize"
                       and e["data"].get("result") == "blocked")
        self.assertEqual(blocked["data"]["rule"], "blocked_pattern")
        self.assertEqual(blocked["data"]["risk"], 100)

        req = next(e for e in guard if e["event"] == "confirmation_request")
        self.assertTrue(req["data"]["confirm_id"].startswith("confirm-"))
        self.assertEqual(req["data"]["source"], "safety")
        self.assertIn("reason", req["data"])
        self.assertIn("timeout_s", req["data"])

        decision = next(e for e in guard
                        if e["event"] == "confirmation_decision"
                        and e["data"].get("timed_out") is True)
        self.assertFalse(decision["data"]["approved"])
        self.assertEqual(decision["data"]["source"], "webui")
        self.assertIn("approval timed out", decision["data"]["reason"])

        denied = next(e for e in guard
                      if e["event"] == "authorize"
                      and e["data"].get("result") == "denied"
                      and e["data"].get("timed_out") is True)
        self.assertTrue(denied["data"]["timed_out"])
        self.assertIn("confirm_id", denied["data"])
        self.assertIn("source", denied["data"])

        # Fail-closed confirmation exception must also emit a logger warning.
        warnings = [e for e in events
                    if e.get("type") == "log"
                    and e.get("level") == "WARNING"
                    and "confirmation failed" in e["data"].get("message", "")]
        self.assertTrue(warnings)
        raw = self.raw_logs(state)
        self.assertNotIn(secret, raw)
        self.assertNotIn(remembered, raw)

    # -- frames ----------------------------------------------------------
    def test_frames_selection_private_refusal_and_producer_recovery(self):
        state = self.configure()
        src, notice = frames.resolve_frame_source("synthetic")
        self.assertEqual(src.name, "synthetic")
        self.assertIn("synthetic", notice)

        with patched_env({}, remove=("DISPLAY", "WAYLAND_DISPLAY",
                                     "XDG_SESSION_TYPE")):
            with self.assertRaises(frames.BackendUnavailable):
                frames.resolve_frame_source("synthetic", private_scope=True)

        secret = "sk-framesecretvalue123456"
        raw_pixel_marker = b"RAWFRAMEPIXELMARKER"

        class FlakySource:
            name = "flaky-test"

            def __init__(self):
                self.calls = 0

            def grab(self, seq):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError(
                        "first grab failed Authorization: Bearer " + secret +
                        " data:image/png;base64,QUJDREVGRw==")
                return frames.Frame(
                    seq=seq, timestamp=time.monotonic(), width=2, height=2,
                    source=self.name, pixels=raw_pixel_marker)

        buf = frames.LatestFrameBuffer()
        producer = frames.FrameProducer(FlakySource(), buf, fps=100)
        producer.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and buf.produced < 2:
                time.sleep(0.01)
        finally:
            producer.stop()
            producer.join(timeout=2.0)

        # Auto fallback path logs a capture fallback event too.
        with patched_env({"WAYLAND_DISPLAY": "wayland-test"},
                         remove=("DISPLAY", "XDG_SESSION_TYPE")):
            with patch("openskydive.frames.wayland_frame_source",
                       side_effect=frames.BackendUnavailable("grim missing")), \
                    patch("openskydive.portal.PortalFrameSource",
                          side_effect=frames.BackendUnavailable("portal missing")):
                fallback_src, fallback_notice = frames.resolve_frame_source("auto")
        self.assertEqual(fallback_src.name, "synthetic")
        self.assertIn("fallback", fallback_notice)

        events = self.read_events(state)
        capture = [e for e in events if e.get("type") == "capture"]
        names = {e["event"] for e in capture}
        for expected in (
            "source_selected", "source_fallback", "private_refused",
            "display_detected", "producer_started", "grab_error",
            "producer_recovered", "producer_stopped",
        ):
            self.assertIn(expected, names)
        selected = [e for e in capture if e["event"] == "source_selected"]
        self.assertTrue(any(e["data"].get("backend") == "synthetic"
                            for e in selected))
        refusal = next(e for e in capture
                       if e["event"] == "private_refused")
        self.assertTrue(refusal["data"]["private"])
        self.assertIn("reason", refusal["data"])
        grab_error = next(e for e in capture if e["event"] == "grab_error")
        self.assertEqual(grab_error["data"]["source"], "flaky-test")
        self.assertIn("[redacted]", grab_error["data"]["error"])
        recovered = next(e for e in capture
                         if e["event"] == "producer_recovered")
        self.assertGreaterEqual(recovered["data"]["seq"], 1)
        stopped = next(e for e in capture if e["event"] == "producer_stopped")
        self.assertGreaterEqual(stopped["data"]["frames"], 2)

        raw = self.raw_logs(state)
        self.assertNotIn(secret, raw)
        self.assertNotIn("base64,", raw)
        self.assertNotIn(raw_pixel_marker.decode(), raw)

    # -- portal ----------------------------------------------------------
    def test_portal_session_events_private_violation_and_cleanup(self):
        state = self.configure()
        with patched_env({}, remove=("WAYLAND_DISPLAY", "DISPLAY")):
            with self.assertRaises(frames.BackendUnavailable):
                portal.PortalFrameSource()

        def make_private_source():
            src = object.__new__(portal.PortalFrameSource)
            src.private = True
            src._node_id = None
            src.source_type = None
            src._select_opts = portal.select_sources_opts(True)
            return src

        screen_response = (
            "(uint32 0, {'streams': <[(uint32 31, "
            "{'position': <(0, 0)>, 'size': <(1280, 720)>, "
            "'source_type': <uint32 1>})]>})")
        window_response = (
            "(uint32 0, {'streams': <[(uint32 41, "
            "{'size': <(800, 600)>, 'source_type': <uint32 2>})]>})")

        def fake_call_factory(start_out):
            def fake_call(self, method, *args, timeout=25):
                if method == "CreateSession":
                    return "(uint32 0, @a{sv} {})", 0
                if method == "SelectSources":
                    return "(uint32 0, @a{sv} {})", 0
                if method == "Start":
                    return start_out, 0
                return "", 1
            return fake_call

        violating = make_private_source()
        with patch.object(portal.PortalFrameSource, "_call",
                          new=fake_call_factory(screen_response)):
            with self.assertRaises(frames.BackendUnavailable):
                violating._ensure_session()

        accepted = make_private_source()
        with patch.object(portal.PortalFrameSource, "_call",
                          new=fake_call_factory(window_response)):
            node_id = accepted._ensure_session()
        self.assertEqual(node_id, 41)
        accepted._proc = None
        accepted._buf = bytearray(b"secretpngbytes")
        accepted._frames = [b"framebytes"]
        accepted.close()

        fatal = portal._pipewire_plugin_available
        with patch("openskydive.portal.shutil.which", return_value=None), \
                patched_env({"OPENSKYDIVE_GST_PLUGIN_PATH":
                             str(self.tmp / "no-plugins")}):
            ok, message = fatal()
        self.assertFalse(ok)
        self.assertIn("pipewiresrc", message)

        events = self.read_events(state)
        portal_events = [e for e in events if e.get("component") == "portal"]
        names = {e["event"] for e in portal_events}
        for expected in (
            "backend_unavailable", "session_opened", "select_sources",
            "start", "private_source_violation", "close",
            "feature_gate_failed",
        ):
            self.assertIn(expected, names)
        start = next(e for e in portal_events if e["event"] == "start")
        self.assertEqual(start["data"]["node_id"], 41)
        self.assertEqual(start["data"]["source_type"], 2)
        self.assertTrue(start["data"]["private"])
        violation = next(e for e in portal_events
                         if e["event"] == "private_source_violation")
        self.assertEqual(violation["data"]["source_type"], 1)
        self.assertEqual(violation["data"]["expected_source_type"], 2)
        closed = next(e for e in portal_events if e["event"] == "close")
        self.assertEqual(closed["data"]["discarded_frames"], 1)
        self.assertEqual(closed["data"]["discarded_bytes"], len(b"secretpngbytes"))
        raw = self.raw_logs(state)
        self.assertNotIn("secretpngbytes", raw)
        self.assertNotIn("framebytes", raw)

    # -- server lifecycle ------------------------------------------------
    def test_server_lifecycle_start_status_idle_and_shutdown(self):
        state = self.configure()

        class FakeSystemd:
            def __init__(self):
                self.active = False
                self.calls = []

            def runner(self, action):
                self.calls.append(action)
                if action == "start":
                    self.active = True
                elif action == "stop":
                    self.active = False
                return True

            def is_active(self):
                return self.active

            def ready(self):
                return self.active

        fake = FakeSystemd()
        clock = [0.0]
        mgr = server_lifecycle.ServerIdleManager(
            service="dexter-test.service",
            idle_s=10.0,
            poll_s=0.01,
            runner=fake.runner,
            is_active=fake.is_active,
            available=lambda: True,
            ready=fake.ready,
            clock=lambda: clock[0],
            log=lambda _message: None,
            min_load_gpu_mb=0,
            min_memory_mb=0,
            min_gpu_mb=0,
            memory_free_mb=lambda: 9999.0,
            gpu_free_mb=lambda: 9999.0,
        )
        self.assertTrue(mgr.ensure_loaded(timeout_s=1.0))
        mgr.touch()
        clock[0] = 11.0
        self.assertTrue(mgr.check_idle())
        self.assertTrue(mgr.ensure_loaded(timeout_s=1.0))
        mgr.shutdown()
        self.assertEqual(fake.calls, ["start", "stop", "start", "stop"])

        events = self.read_events(state)
        life = [e for e in events if e.get("type") == "lifecycle"]
        names = {e["event"] for e in life}
        for expected in ("start", "loaded", "status", "idle_unload",
                         "unloaded", "shutdown"):
            self.assertIn(expected, names)
        kinds = [e["data"].get("kind") for e in life
                 if e["event"] == "status"]
        self.assertIn("loading", kinds)
        self.assertIn("loaded", kinds)
        self.assertIn("idle-unloaded", kinds)
        idle = next(e for e in life if e["event"] == "idle_unload")
        self.assertEqual(idle["data"]["service"], "dexter-test.service")
        self.assertEqual(idle["data"]["idle_s"], 10.0)
        unload_reasons = {e["data"].get("reason") for e in life
                          if e["event"] == "unloaded"}
        self.assertEqual(unload_reasons, {"idle", "app_exit"})

    # -- hex_stt ---------------------------------------------------------
    def test_hex_stt_model_calls_busy_error_redaction_and_no_audio(self):
        state = self.configure(log_bodies=True)
        audio = self.tmp / "clip.wav"
        audio_marker = b"RIFFUNIQUEAUDIOMARKER0123456789"
        audio.write_bytes(audio_marker)
        secret = "sk-hexinintegrationsecret123456"

        good = write_shim(self.tmp / "hex-good", """
import json
print(json.dumps({"version": 6, "status": "transcript",
                  "text": "click at 42,77"}))
""")
        model_dir = self.tmp / "hex-models"
        model_dir.mkdir()
        (model_dir / "parakeet-test-model.gguf").write_bytes(b"GGUF")
        with patched_env({"HEX_BIN": str(good),
                          "HEX_MODELS_DIR": str(model_dir),
                          "HEX_STT_MODEL": "parakeet-test-model"}):
            self.assertEqual(hex_stt.find_hex(), str(good))
            self.assertIsNotNone(hex_stt.local_model_file())
            self.assertTrue(hex_stt.is_available())
            text = hex_stt.transcribe(
                audio, model="parakeet-test-model", language="en")
        self.assertEqual(text, "click at 42,77")

        counter = self.tmp / "busy-count.txt"
        busy = write_shim(self.tmp / "hex-busy", f"""
import json, pathlib, sys
p = pathlib.Path({str(counter)!r})
n = int(p.read_text()) if p.exists() else 0
p.write_text(str(n + 1))
if n == 0:
    print(json.dumps({{"version": 6, "status": "error", "code": "busy",
                      "message": "model is busy"}}))
else:
    print(json.dumps({{"version": 6, "status": "transcript",
                      "text": "retried ok"}}))
""")
        text2 = hex_stt.transcribe(
            audio, hex_bin=str(busy), model="parakeet-test-model",
            busy_retries=1, busy_backoff=0.0, sleep=lambda _s: None)
        self.assertEqual(text2, "retried ok")

        bad = write_shim(self.tmp / "hex-bad", f"""
import sys
sys.stderr.write("Authorization: Bearer {secret} " + "z" * 5000)
raise SystemExit(2)
""")
        with self.assertRaises(RuntimeError) as ctx:
            hex_stt.transcribe(audio, hex_bin=str(bad),
                               model="parakeet-test-model")
        self.assertIn("exit code 2", str(ctx.exception))

        slow = write_shim(self.tmp / "hex-slow", """
import time
time.sleep(0.5)
print('{"status":"transcript","text":"too late"}')
""")
        with self.assertRaises(RuntimeError) as ctx:
            hex_stt.transcribe(audio, hex_bin=str(slow), timeout=0.05,
                               model="parakeet-test-model")
        self.assertIn("timed out", str(ctx.exception))

        events = self.read_events(state)
        stt = [e for e in events if e.get("type") == "stt"]
        stt_names = {e["event"] for e in stt}
        for expected in ("hex_discovery", "model_discovery", "availability",
                         "model_selected"):
            self.assertIn(expected, stt_names)

        calls = [e for e in events
                 if e.get("type") == "model_call"
                 and e.get("component") == "stt.hex"]
        statuses = [e["data"]["status"] for e in calls]
        self.assertIn("ok", statuses)
        self.assertIn("busy", statuses)
        self.assertIn("error", statuses)
        self.assertIn("timeout", statuses)

        ok_call = next(e for e in calls if e["data"]["status"] == "ok")
        self.assertEqual(ok_call["data"]["backend"], "hex")
        self.assertEqual(ok_call["data"]["endpoint"], "local:hex transcribe")
        self.assertEqual(ok_call["data"]["model"], "parakeet-test-model")
        self.assertEqual(ok_call["data"]["request"]["audio"]["name"], "clip.wav")
        self.assertEqual(ok_call["data"]["request"]["audio"]["bytes"],
                         len(audio_marker))
        self.assertIn("sha256", ok_call["data"]["request"]["audio"])
        self.assertEqual(ok_call["data"]["response"]["text"], "click at 42,77")
        self.assertIn("attempt", ok_call["data"]["extra"])

        busy_call = next(e for e in calls if e["data"]["status"] == "busy")
        self.assertTrue(busy_call["data"]["extra"]["retrying"])
        self.assertEqual(busy_call["data"]["extra"]["attempt"], 1)

        error_call = next(e for e in calls
                          if e["data"]["status"] == "error"
                          and "Authorization" in e["data"]["error"])
        self.assertIn("[redacted]", error_call["data"]["error"])
        self.assertLess(len(error_call["data"]["error"]), 500)

        raw = self.raw_logs(state)
        self.assertNotIn(audio_marker.decode(), raw)
        self.assertNotIn(audio_marker.hex(), raw)
        self.assertNotIn(secret, raw)
        self.assertNotIn("z" * 1000, raw)

    def test_hex_stt_bodies_off_hides_text_and_pcm_cleanup_metadata(self):
        state = self.configure(log_bodies=False)
        audio = self.tmp / "speech.wav"
        audio.write_bytes(b"RIFFPCMUNIQUEAUDIOMARKER987654321")
        good = write_shim(self.tmp / "hex-good2", """
import json
print(json.dumps({"version": 6, "status": "transcript",
                  "text": "hidden transcript words"}))
""")
        self.assertEqual(
            hex_stt.transcribe(audio, hex_bin=str(good),
                               model="parakeet-test-model"),
            "hidden transcript words",
        )
        events = self.read_events(state)
        call = next(e for e in events if e.get("type") == "model_call")
        self.assertNotIn("request", call["data"])
        self.assertNotIn("response", call["data"])
        self.assertIn("request_meta", call["data"])
        self.assertIn("response_meta", call["data"])
        raw = self.raw_logs(state)
        self.assertNotIn("hidden transcript words", raw)
        self.assertNotIn("PCMUNIQUEAUDIOMARKER", raw)

        state2 = self.configure(log_bodies=True)
        good2 = write_shim(self.tmp / "hex-good3", """
import json
print(json.dumps({"version": 6, "status": "transcript",
                  "text": "pcm ok"}))
""")
        pcm_marker = b"PCMUNIQUEAUDIOMARKER000111222333"
        temp_paths = []
        text = hex_stt.transcribe_pcm(
            pcm_marker * 20, rate=16000, channels=1, hex_bin=str(good2),
            model="parakeet-test-model",
            on_temp_path=lambda path: temp_paths.append(path))
        self.assertEqual(text, "pcm ok")
        self.assertEqual(len(temp_paths), 1)
        self.assertFalse(Path(temp_paths[0]).exists())
        events2 = self.read_events(state2)
        pcm_events = [e for e in events2 if e.get("type") == "stt"]
        names = {e["event"] for e in pcm_events}
        self.assertIn("temp_audio", names)
        self.assertIn("temp_audio_cleanup", names)
        created = next(e for e in pcm_events if e["event"] == "temp_audio")
        self.assertEqual(created["data"]["pcm_bytes"], len(pcm_marker) * 20)
        self.assertEqual(created["data"]["temp_path"], temp_paths[0])
        cleanup = next(e for e in pcm_events
                       if e["event"] == "temp_audio_cleanup")
        self.assertTrue(cleanup["data"]["removed"])
        raw2 = self.raw_logs(state2)
        self.assertNotIn(pcm_marker.decode(), raw2)
        self.assertNotIn("PCMUNIQUEAUDIOMARKER", raw2)
        self.assertNotIn("base64,", raw2)

    # -- stop / globalkey / keywatch ------------------------------------
    def test_stop_watchers_agent_tag_suppression_and_cleanup(self):
        state = self.configure()
        secret = "sk-watcherintegrationsecret123456"

        class StubSession:
            def __init__(self):
                self.calls = []
                self.stop_count = 0

            def handle_key(self, key, source="", tag=0):
                self.calls.append((key, source, tag))
                return False

            def stop(self):
                self.stop_count += 1

        clock = [10.0]
        session = StubSession()
        watcher = globalkey.GlobalGrabWatcher(
            session, source="test-global", clock=lambda: clock[0])
        watcher._warn("XInput2 missing Authorization: Bearer " + secret)
        self.assertFalse(watcher.handle_key("Escape", tag=stop.EVENT_TAG))
        self.assertEqual(session.calls, [])
        self.assertFalse(watcher.handle_key("Escape"))
        clock[0] = 10.1
        self.assertTrue(watcher.handle_key("Escape"))
        self.assertEqual(watcher.reason, stop.STOP_REASON)
        self.assertEqual(watcher.stop_source, "test-global")
        self.assertEqual(session.stop_count, 1)

        key_session = StubSession()
        key_watcher = keywatch.KeyWatcher(
            key_session, fd=-1, source="test-key", clock=lambda: clock[0])
        self.assertFalse(key_watcher.handle_key("Escape", tag=stop.EVENT_TAG))
        clock[0] = 20.0
        self.assertFalse(key_watcher.handle_key("Escape"))
        clock[0] = 20.1
        self.assertTrue(key_watcher.handle_key("Escape"))
        self.assertEqual(key_watcher.stop_source, "test-key")
        self.assertEqual(key_session.stop_count, 1)

        # ChannelMonitor dead/EOF and stop signal logging.
        monitor, channel = stop.ChannelMonitor.new(clock=lambda: 5.0)
        channel.send(stop.Signal.STOP)
        evs = monitor.drain()
        self.assertTrue(evs)
        monitor2, channel2 = stop.ChannelMonitor.new(clock=lambda: 6.0)
        channel2.close()
        evs2 = monitor2.drain()
        self.assertTrue(evs2)
        self.assertTrue(monitor2.dead)

        # HeldInput cleanup and failed release logging.
        held = stop.HeldInput()
        released = []
        held.hold_key("a", lambda _kind, name: released.append(name))

        def fail_release(_kind, name):
            raise RuntimeError("release failed " + secret)

        held.hold_button("left", fail_release)
        items = held.let_go()
        self.assertEqual(len(items), 2)
        self.assertEqual(released, ["a"])
        self.assertEqual(len(held.last_errors), 1)

        events = self.read_events(state)
        stop_events = [e for e in events if e.get("type") == "stop"]
        input_events = [e for e in events if e.get("type") == "input"]
        stop_names = {e["event"] for e in stop_events}
        for expected in ("monitor_warning", "agent_tag_ignored",
                         "esc_esc_stop", "stop_signal", "monitor_dead"):
            self.assertIn(expected, stop_names)
        warning = next(e for e in stop_events
                       if e["event"] == "monitor_warning")
        self.assertIn("[redacted]", warning["data"]["warning"])
        esc = next(e for e in stop_events if e["event"] == "esc_esc_stop")
        self.assertEqual(esc["data"]["reason"], stop.STOP_REASON)
        self.assertEqual(esc["data"]["source"], "test-global")
        self.assertEqual(esc["data"]["tag"], 0)
        agent_ignored = [e for e in stop_events
                         if e["event"] == "agent_tag_ignored"]
        self.assertTrue(agent_ignored)
        self.assertEqual(agent_ignored[0]["data"]["tag"], stop.EVENT_TAG)

        input_names = {e["event"] for e in input_events}
        self.assertIn("held_release", input_names)
        self.assertIn("held_release_failed", input_names)
        held_event = next(e for e in input_events
                          if e["event"] == "held_release")
        self.assertEqual(held_event["data"]["released"], 2)
        self.assertEqual(held_event["data"]["errors"], 1)

        raw = self.raw_logs(state)
        self.assertNotIn(secret, raw)


if __name__ == "__main__":
    unittest.main()
