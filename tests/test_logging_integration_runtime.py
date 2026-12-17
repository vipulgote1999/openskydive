"""Runtime logging integration tests for providers/session/verify/actions.

Every test configures logging into its own temporary directory and shuts it
down again so the global logging state is restored for other test modules.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openskydive import logging_utils as lu
from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import (
    ActionExecutor,
    SyntheticInputBackend,
)
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import (
    D1OmniProvider,
    DexterProvider,
    FallbackProvider,
    MockProvider,
    OpenAICompatibleProvider,
    ProviderError,
    RealtimeAudioProvider,
)
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.verify import (
    HeuristicVerifier,
    OpenAICompatibleVerifier,
    VerificationError,
    VerificationResult,
)


FRAME = SyntheticFrameSource(64, 48).grab(0)


def _find_omitted(obj, mime_prefix=None):
    found = []

    def walk(value):
        if isinstance(value, dict):
            if value.get("omitted") is True:
                mime = str(value.get("mime", ""))
                if mime_prefix is None or mime.startswith(mime_prefix):
                    found.append(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(obj)
    return found


class LoggingIntegrationRuntimeTests(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-log-runtime-")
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

    def configure(self, **kwargs):
        if "log_dir" not in kwargs:
            kwargs["log_dir"] = self.log_dir
        kwargs.setdefault("console_level", logging.CRITICAL)
        self.state = lu.configure_logging(**kwargs)
        return self.state

    def lines(self):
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
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def text(self):
        path = Path(self.state.text_path)
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # -- OpenAI-compatible provider -------------------------------------
    def test_openai_compatible_non_stream_logs_full_body_and_sanitizes_image(self):
        self.configure(log_bodies=True)
        secret = "sk-runtime-log-secret-1234567890"
        query_secret = "querytokensecret1234567890"
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content":
                    '{"actions":[{"kind":"click","x":12,"y":34}]}'}}]}

        provider = OpenAICompatibleProvider(
            secret,
            base_url=f"http://127.0.0.1:9/v1?api_key={query_secret}",
            model="runtime-model",
            transport=transport,
            stream=False,
            reasoning_effort="low",
        )
        acts = provider.plan("UNIQUE_RUNTIME_PROMPT_alpha", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 12, "y": 34})])

        records = [r for r in self.lines() if r["type"] == "model_call"]
        self.assertTrue(records)
        rec = records[-1]
        self.assertEqual(rec["component"], "provider.openai-compatible")
        self.assertTrue(str(rec["call_id"]).startswith("call-"))
        data = rec["data"]
        self.assertEqual(data["model"], "runtime-model")
        self.assertEqual(data["backend"], "openai-compatible")
        self.assertEqual(data["status"], "ok")
        self.assertGreaterEqual(data["duration_ms"], 0.0)
        self.assertIn("127.0.0.1", data["endpoint"])
        self.assertNotIn("?api_key=", data["endpoint"])
        self.assertNotIn(query_secret, data["endpoint"])

        request = data["request"]
        self.assertEqual(request["model"], "runtime-model")
        self.assertEqual(request["reasoning_effort"], "low")
        self.assertNotIn("stream", request)
        user_content = request["messages"][-1]["content"]
        self.assertTrue(any(
            "UNIQUE_RUNTIME_PROMPT_alpha" in str(part.get("text", ""))
            for part in user_content if isinstance(part, dict)))
        self.assertTrue(_find_omitted(request, "image/"))
        response = data["response"]
        self.assertIn("actions", response["content"])
        self.assertEqual(response["parsed"]["actions"][0]["kind"], "click")
        self.assertEqual(response["actions"][0]["args"],
                         {"x": 12, "y": 34})
        self.assertFalse(response["streamed"])

        raw = self.raw()
        self.assertIn("UNIQUE_RUNTIME_PROMPT_alpha", raw)
        self.assertNotIn(secret, raw)
        self.assertNotIn(query_secret, raw)
        self.assertNotIn("data:image/png;base64", raw)
        self.assertNotIn("data:image", raw)
        self.assertNotIn(secret, self.text())

    def test_openai_compatible_stream_logs_assembled_content_and_usage(self):
        self.configure(log_bodies=True)
        secret = "sk-stream-log-secret-1234567890"
        events = [
            {"choices": [{"delta": {"content": '{"actions":[{"kind":"click",'}}]},
            {"choices": [{"delta": {"content": '"x":7,"y":8}]}'},
                         "finish_reason": "stop"}]},
            {"choices": [], "usage": {
                "prompt_tokens": 9, "completion_tokens": 12,
                "total_tokens": 21}},
        ]
        sse = "".join(
            "data: " + json.dumps(event) + "\n\n" for event in events
        ) + "data: [DONE]\n\n"

        provider = OpenAICompatibleProvider(
            secret,
            base_url="http://127.0.0.1:9/v1",
            model="stream-model",
            transport=lambda payload: sse,
            stream=True,
            reasoning_effort="minimal",
        )
        acts = provider.plan("STREAM_PROMPT_zeta", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 7, "y": 8})])

        recs = [
            r for r in self.lines()
            if r["type"] == "model_call"
            and r["component"] == "provider.openai-compatible"
        ]
        self.assertTrue(recs)
        rec = recs[-1]
        data = rec["data"]
        request = data["request"]
        self.assertEqual(request["model"], "stream-model")
        self.assertIs(request["stream"], True)
        self.assertEqual(request["stream_options"],
                         {"include_usage": True})
        self.assertEqual(request["reasoning_effort"], "minimal")
        self.assertIn("STREAM_PROMPT_zeta",
                      json.dumps(request["messages"]))
        response = data["response"]
        self.assertIs(response["streamed"], True)
        self.assertEqual(response["finish_reason"], "stop")
        self.assertEqual(response["usage"], {
            "prompt_tokens": 9, "completion_tokens": 12,
            "total_tokens": 21})
        self.assertEqual(response["usage_chunk"], response["usage"])
        self.assertEqual(data["usage"], response["usage"])
        self.assertIn('"x":7,"y":8', response["content"])
        self.assertIn("127.0.0.1", data["endpoint"])
        self.assertIn("/v1/chat/completions", data["endpoint"])
        raw = self.raw()
        self.assertNotIn(secret, raw)
        self.assertNotIn("data:image", raw)
        self.assertTrue(_find_omitted(data["request"], "image/"))

    def test_openai_compatible_transport_error_is_redacted_and_timed(self):
        self.configure(log_bodies=True)
        secret = "sk-provider-error-secret-1234567890"
        plain = "plainsecret123456"

        def boom(payload):
            raise TimeoutError(
                f"timed out contacting upstream Authorization: Bearer "
                f"{secret}\napi_key={plain}")

        provider = OpenAICompatibleProvider(
            secret, transport=boom, stream=False)
        with self.assertRaises(ProviderError):
            provider.plan("UNIQUE_ERROR_PROMPT", FRAME, [])
        recs = [
            r for r in self.lines()
            if r["type"] == "model_call"
            and r["component"] == "provider.openai-compatible"
        ]
        self.assertTrue(recs)
        rec = recs[-1]
        self.assertEqual(rec["level"], "ERROR")
        data = rec["data"]
        self.assertEqual(data["status"], "error")
        self.assertIn("[redacted]", data["error"])
        self.assertNotIn("\n", data["error"])
        self.assertGreaterEqual(data["duration_ms"], 0.0)
        self.assertTrue(rec["call_id"])
        raw = self.raw()
        for leaked in (secret, plain, "sk-live"):
            self.assertNotIn(leaked, raw)
        self.assertNotIn(secret, self.text())

    # -- Dexter provider -------------------------------------------------
    def test_dexter_legacy_transport_logs_actions_without_media(self):
        self.configure(log_bodies=True)
        token = "tok-dexter-log-secret-123456"

        provider = DexterProvider(
            url=f"ws://127.0.0.1:8765/ws?token={token}",
            transport=lambda instruction, png: {
                "status": "none",
                "gestures": [{"gesture": "click", "x": 9, "y": 10}],
            },
        )
        acts = provider.plan("UNIQUE_DEXTER_PROMPT", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 9, "y": 10})])

        recs = self.lines()
        mc = [
            r for r in recs
            if r["type"] == "model_call"
            and r["component"] == "provider.dexter"
        ]
        self.assertTrue(mc)
        data = mc[-1]["data"]
        self.assertEqual(data["backend"], "dexter")
        self.assertEqual(data["status"], "ok")
        req = data["request"]
        self.assertEqual(req["instruction"], "UNIQUE_DEXTER_PROMPT")
        self.assertEqual(req["protocol_version"], 106)
        self.assertTrue(req["frames"])
        for frame_meta in req["frames"]:
            self.assertEqual(set(frame_meta),
                             {"seq", "width", "height", "source"})
            self.assertEqual(frame_meta["width"], 64)
        self.assertEqual(data["response"]["actions"][0]["kind"], "click")
        self.assertEqual(data["response"]["actions"][0]["args"],
                         {"x": 9, "y": 10})
        self.assertEqual(data["response"]["step_status"], "none")
        events = [
            r for r in recs
            if r["type"] == "provider"
            and r["component"] == "provider.dexter"
        ]
        self.assertTrue(any(r["event"] == "dexter_transport_request"
                            for r in events))
        transport_ev = next(r for r in events
                            if r["event"] == "dexter_transport_request")
        self.assertGreater(transport_ev["data"]["request"]["frame_bytes"], 0)
        self.assertEqual(
            transport_ev["data"]["response"]["actions"][0]["kind"], "click")

        raw = self.raw()
        self.assertIn("ws://127.0.0.1:8765/ws", raw)
        self.assertNotIn(token, raw)
        self.assertNotIn("data:image", raw)
        self.assertNotIn("iVBOR", raw)
        self.assertNotIn("/9j/", raw)
        self.assertNotIn("frame_png_b64", raw)

    def test_dexter_vla_protocol_logs_rows_and_handshake_without_jpeg(self):
        try:
            import msgpack
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("dexter client deps not installed")
        self.configure(log_bodies=True)

        class FakeWS:
            def __init__(self):
                self.session_id = None

            def send(self, data):
                self.last = msgpack.unpackb(data)

            def recv(self, timeout=None):
                kind = self.last.get("type")
                if kind == "config":
                    reply = {"type": "server_config",
                             "protocol_version": 106,
                             "model": "dexter-1-0.8b"}
                elif kind == "view":
                    reply = {"type": "view_set",
                             "capture": {"x": 0, "y": 0,
                                         "w": 64, "h": 48}}
                elif kind == "warmup":
                    reply = {"type": "warmup_done"}
                elif kind == "session_begin":
                    self.session_id = self.last["session_id"]
                    reply = {"type": "session_ready",
                             "session_id": self.session_id}
                elif kind == "obs":
                    if self.last.get("request"):
                        reply = {"type": "actions",
                                 "session_id": self.session_id,
                                 "rows": [[0.5, 0.5, 1, 0, 0],
                                          [0.5, 0.5, 0, 0, 0]],
                                 "inference_ms": 12.5,
                                 "step_status": "none"}
                    else:
                        reply = {"type": "obs_ack",
                                 "session_id": self.session_id,
                                 "frame_id": self.last.get("frame_id")}
                elif kind == "session_end":
                    reply = {"type": "session_ended",
                             "session_id": self.last["session_id"]}
                else:
                    raise AssertionError(f"unexpected recv after {kind}")
                return msgpack.packb(reply)

            def close(self):
                pass

        provider = DexterProvider(
            url="ws://127.0.0.1:8765/ws",
            ws_connect=lambda *a, **k: FakeWS(),
        )
        try:
            acts = provider.plan("UNIQUE_VLA_PROMPT", FRAME, [])
        finally:
            provider.close()
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 32, "y": 24})])

        recs = self.lines()
        mc = [
            r for r in recs
            if r["type"] == "model_call"
            and r["component"] == "provider.dexter"
        ]
        self.assertTrue(mc)
        data = mc[-1]["data"]
        req = data["request"]
        self.assertEqual(req["instruction"], "UNIQUE_VLA_PROMPT")
        self.assertEqual(req["view_key"], [64, 48])
        self.assertEqual(req["obs_count"], 12)
        self.assertEqual(req["protocol_version"], 106)
        self.assertEqual(req["model"], "dexter-1-0.8b")
        resp = data["response"]
        self.assertEqual(resp["rows"],
                         [[0.5, 0.5, 1, 0, 0], [0.5, 0.5, 0, 0, 0]])
        self.assertEqual(resp["step_status"], "none")
        self.assertFalse(resp["complete"])
        self.assertFalse(resp["impossible"])
        self.assertEqual(resp["actions"][0]["kind"], "click")
        self.assertEqual(resp["actions"][0]["args"], {"x": 32, "y": 24})
        event_names = {
            r["event"] for r in recs
            if r["type"] == "provider"
            and r["component"] == "provider.dexter"
        }
        self.assertIn("dexter_config", event_names)
        self.assertIn("dexter_view_negotiated", event_names)
        self.assertIn("dexter_warmup_done", event_names)
        self.assertIn("dexter_session_begin", event_names)
        raw = self.raw()
        self.assertNotIn("data:image", raw)
        self.assertNotIn("/9j/", raw)
        self.assertNotIn("iVBOR", raw)

    # -- Session ---------------------------------------------------------
    def test_session_logs_correlated_lifecycle_plan_action_verify_retry(self):
        self.configure(log_bodies=True)

        class ScriptedProvider:
            name = "log-provider"
            model = "fake-model"

            def __init__(self):
                self.calls = 0
                self.instructions = []

            def plan(self, instruction, frame, history):
                self.calls += 1
                self.instructions.append(instruction)
                if self.calls == 1:
                    return [Action("click", {"x": 5, "y": 6},
                                   "log-provider")]
                if self.calls == 3:
                    # New no-progress fail-fast: make visible action progress
                    # after the rejected verification so the second verify
                    # (and retry logging lifecycle) still runs.
                    return [Action("click", {"x": 5, "y": 7},
                                   "log-provider")]
                return []

        class ScriptedVerifier:
            name = "log-verifier"

            def __init__(self):
                self.outcomes = [
                    VerificationResult(False, "not done yet", 0.2,
                                       "log-verifier"),
                    VerificationResult(True, "done visible", 0.9,
                                       "log-verifier"),
                ]

            def verify(self, instruction, frame=None, history=None,
                       result_events=None, attempts=1):
                return self.outcomes.pop(0)

        provider = ScriptedProvider()
        session = AgentSession(
            SyntheticFrameSource(320, 200),
            SyntheticInputBackend(),
            provider,
            guard=SafetyGuard(),
            overlay=HeadlessOverlay(),
            config=SessionConfig(
                fps=50, frame_wait_timeout=0.05,
                post_action_settle_s=0.0, instant_commands=False,
                verifier=ScriptedVerifier(), max_re_verifications=2),
        )
        result = session.run_instruction("UNIQUE_SESSION_TASK_omega")
        self.assertTrue(result.verified)
        self.assertIsNone(result.stopped_by)
        self.assertEqual(provider.calls, 4)
        self.assertIn("Verifier rejected", provider.instructions[2])
        self.assertIn("not done yet", provider.instructions[2])

        session.queue_steer("STEER_TEXT_omega")
        session.stop()

        recs = self.lines()
        init = [r for r in recs
                if r["type"] == "config"
                and r["event"] == "session_init"]
        self.assertEqual(len(init), 1)
        self.assertEqual(init[0]["session_id"], session.session_id)
        self.assertEqual(init[0]["data"]["provider"], "log-provider")
        self.assertEqual(init[0]["data"]["provider_model"], "fake-model")
        self.assertEqual(init[0]["data"]["verifier"], "log-verifier")
        self.assertEqual(init[0]["data"]["mode"], "drive")

        run_starts = [r for r in recs if r["event"] == "run_start"]
        self.assertEqual(len(run_starts), 1)
        start = run_starts[0]
        self.assertEqual(start["session_id"], session.session_id)
        self.assertTrue(start["run_id"])
        self.assertTrue(start["instruction_id"])
        self.assertEqual(start["data"]["instruction"],
                         "UNIQUE_SESSION_TASK_omega")
        self.assertEqual(start["data"]["provider"], "log-provider")

        state_events = [r for r in recs if r["type"] == "session"
                        and r["event"] == "state"]
        states = [r["data"]["state"] for r in state_events]
        self.assertIn("running", states)
        self.assertIn("idle", states)
        self.assertIn("stopped", states)
        for rec in state_events:
            self.assertEqual(rec["session_id"], session.session_id)

        session_events = [r for r in recs
                          if r["event"] == "session_event"]
        kinds = [r["data"]["kind"] for r in session_events]
        for expected in ("instruction", "input_mode", "perceived",
                         "executed", "verify"):
            self.assertIn(expected, kinds)
        perceived = next(r for r in session_events
                         if r["data"]["kind"] == "perceived")
        self.assertIsNone(perceived["data"]["args"])
        self.assertIn("frame seq=", perceived["data"]["text"])

        corr = (start["session_id"], start["run_id"],
                start["instruction_id"])
        plan_events = [r for r in recs if r["type"] == "plan"]
        self.assertGreaterEqual(len(plan_events), 3)
        for rec in plan_events:
            self.assertEqual(
                (rec["session_id"], rec["run_id"], rec["instruction_id"]),
                corr)
        first_plan = plan_events[0]
        self.assertEqual(first_plan["data"]["source"], "log-provider")
        self.assertEqual(first_plan["data"]["planned_count"], 1)
        self.assertEqual(first_plan["data"]["actions"][0]["kind"], "click")
        self.assertEqual(first_plan["data"]["actions"][0]["args"],
                         {"x": 5, "y": 6})
        self.assertEqual(first_plan["data"]["instruction"],
                         "UNIQUE_SESSION_TASK_omega")
        self.assertFalse(first_plan["data"]["instant"])

        outcomes = [r for r in recs
                    if r["type"] == "action"
                    and r["event"] == "action_outcome"]
        self.assertTrue(outcomes)
        executed = next(r for r in outcomes
                        if r["data"]["outcome"] == "executed")
        self.assertEqual(executed["data"]["kind"], "click")
        self.assertEqual(executed["data"]["args"], {"x": 5, "y": 6})
        self.assertGreaterEqual(executed["data"]["duration_ms"], 0.0)
        self.assertEqual(
            (executed["session_id"], executed["run_id"],
             executed["instruction_id"]),
            corr)

        verifies = [r for r in recs
                    if r["type"] == "verify"
                    and r["event"] == "verify"]
        self.assertEqual([r["data"]["attempt"] for r in verifies], [1, 2])
        self.assertEqual([r["data"]["verified"] for r in verifies],
                         [False, True])
        self.assertEqual([r["data"]["outcome"] for r in verifies],
                         ["rejected", "accepted"])
        self.assertEqual(verifies[1]["data"]["reason"], "done visible")
        for rec in verifies:
            self.assertEqual(
                (rec["session_id"], rec["run_id"], rec["instruction_id"]),
                corr)
        retries = [r for r in recs
                   if r["type"] == "verify"
                   and r["event"] == "verify_retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["data"]["attempt"], 1)
        self.assertEqual(retries[0]["data"]["next_attempt"], 2)
        self.assertIn("Verifier rejected",
                      retries[0]["data"]["feedback_instruction"])
        self.assertEqual(retries[0]["run_id"], start["run_id"])
        planner_done_events = [r for r in recs
                               if r["type"] == "verify"
                               and r["event"] == "planner-done"]
        self.assertTrue(planner_done_events)
        self.assertEqual(planner_done_events[-1]["session_id"],
                         session.session_id)

        result_recs = [r for r in recs
                       if r["type"] == "session"
                       and r["event"] == "result"]
        self.assertEqual(len(result_recs), 1)
        rr = result_recs[0]
        self.assertEqual(
            (rr["session_id"], rr["run_id"], rr["instruction_id"]), corr)
        rdata = rr["data"]
        self.assertEqual(rdata["planned"], 2)
        self.assertEqual(rdata["executed"],
                         ["click x=5 y=6", "click x=5 y=7"])
        self.assertEqual(rdata["blocked"], [])
        self.assertEqual(rdata["denied"], [])
        self.assertIsNone(rdata["stopped_by"])
        self.assertGreaterEqual(rdata["frames_produced"], 0)
        self.assertTrue(rdata["verified"])
        self.assertEqual(rdata["verification_reason"], "done visible")
        self.assertGreaterEqual(rdata["duration_ms"], 0.0)

        stop_events = [r for r in recs
                       if r["type"] == "session" and r["event"] == "stop"]
        self.assertTrue(stop_events)
        self.assertEqual(stop_events[-1]["data"]["source"],
                         "session.stop")
        self.assertEqual(stop_events[-1]["data"]["reason"],
                         "explicit stop")
        steer_events = [r for r in recs
                        if r["type"] == "session"
                        and r["event"] == "steer_queued"]
        self.assertTrue(steer_events)
        self.assertEqual(steer_events[-1]["data"]["source"], "queue")
        self.assertEqual(steer_events[-1]["data"]["text"],
                         "STEER_TEXT_omega")

        raw = self.raw()
        self.assertNotIn("iVBOR", raw)
        self.assertNotIn("data:image", raw)
        self.assertNotIn("/9j/", raw)
        self.assertIn("UNIQUE_SESSION_TASK_omega", raw)

    # -- Verifier --------------------------------------------------------
    def test_verifier_openai_and_heuristic_logging(self):
        self.configure(log_bodies=True)
        secret = "sk-verifier-log-secret-1234567890"
        query_secret = "verifyquerysecret123456"
        raw_reply = json.dumps({
            "verified": True,
            "reason": "UNIQUE_VERIFIER_REASON",
            "confidence": 0.85,
        })
        transport = lambda payload: {
            "choices": [{"message": {"content": raw_reply}}]}

        verifier = OpenAICompatibleVerifier(
            secret,
            base_url=f"http://127.0.0.1:9/v1?token={query_secret}",
            model="verify-model",
            transport=transport,
        )
        frame = SyntheticFrameSource(320, 200).grab(1)
        result = verifier.verify(
            "UNIQUE_VERIFY_TASK", frame=frame,
            history=["click x=1 y=2"],
            result_events=[{"kind": "executed", "text": "click"}],
            attempts=2,
        )
        self.assertTrue(result.verified)
        self.assertEqual(result.reason, "UNIQUE_VERIFIER_REASON")

        mc = [
            r for r in self.lines()
            if r["type"] == "model_call"
            and r["component"] == "verifier.openai-compatible"
        ]
        self.assertTrue(mc)
        rec = mc[-1]
        data = rec["data"]
        self.assertEqual(data["model"], "verify-model")
        self.assertEqual(data["backend"], "openai-compatible")
        self.assertEqual(data["status"], "ok")
        self.assertGreaterEqual(data["duration_ms"], 0.0)
        self.assertIn("127.0.0.1", data["endpoint"])
        self.assertNotIn(query_secret, data["endpoint"])
        req = data["request"]
        self.assertIn("UNIQUE_VERIFY_TASK", json.dumps(req))
        self.assertIn("Actions executed so far", json.dumps(req))
        self.assertTrue(_find_omitted(req, "image/"))
        resp = data["response"]
        self.assertIn("UNIQUE_VERIFIER_REASON", json.dumps(resp["reply"]))
        self.assertIs(resp["verified"], True)
        self.assertEqual(resp["reason"], "UNIQUE_VERIFIER_REASON")
        self.assertAlmostEqual(resp["confidence"], 0.85)
        self.assertEqual(resp["verdict"]["backend"],
                         "openai-compatible:verify-model")
        self.assertEqual(data["extra"]["attempts"], 2)

        raw = self.raw()
        self.assertNotIn(secret, raw)
        self.assertNotIn(query_secret, raw)
        self.assertNotIn("data:image", raw)
        self.assertNotIn("data:image/png;base64", raw)

        def leaky(payload):
            raise RuntimeError(
                f"Authorization failed for key {secret}\napi_key=leak123456")

        bad = OpenAICompatibleVerifier(secret, transport=leaky)
        with self.assertRaises(VerificationError):
            bad.verify("UNIQUE_VERIFY_ERROR")
        mc2 = [
            r for r in self.lines()
            if r["type"] == "model_call"
            and r["component"] == "verifier.openai-compatible"
        ]
        err = mc2[-1]
        self.assertEqual(err["level"], "ERROR")
        self.assertEqual(err["data"]["status"], "error")
        self.assertIn("[redacted]", err["data"]["error"])
        self.assertGreaterEqual(err["data"]["duration_ms"], 0.0)
        raw = self.raw()
        self.assertNotIn(secret, raw)
        self.assertNotIn("leak123456", raw)

        heuristic = HeuristicVerifier()
        verdict = heuristic.verify(
            "UNIQUE_HEURISTIC_TASK",
            result_events=[
                {"kind": "executed", "text": "click"},
                {"kind": "planner-done", "text": "done"},
            ],
            attempts=1,
        )
        self.assertFalse(verdict.verified)
        decisions = [
            r for r in self.lines()
            if r["type"] == "decision"
            and r["component"] == "verifier.heuristic"
        ]
        self.assertTrue(decisions)
        dec = decisions[-1]
        d = dec["data"]
        self.assertEqual(d["backend"], "heuristic")
        self.assertIn("not visually confirmed", d["reason"])
        self.assertAlmostEqual(d["probability"], 0.25)
        self.assertGreaterEqual(d["duration_ms"], 0.0)
        self.assertIn("questions", d)
        self.assertIn("state", d)
        self.assertIn("answers", d)
        self.assertEqual(d["answers"]["verified"], False)
        self.assertIn("event_kinds", d["state"])

    # -- Actions / input backends ---------------------------------------
    def test_open_url_validation_and_executor_error_logging_sanitized(self):
        self.configure(log_bodies=True)
        secret = "urlquerysecret1234567890"
        pass_secret = "urlpasssecret123456"
        error_secret = "sk-action-error-secret-123456"

        with self.assertRaises(ValueError):
            Action("open_url", {
                "url": f"https://user:{pass_secret}@example.com/"
                       f"?token={secret}"})
        with self.assertRaises(ValueError):
            Action("type", {"text": "bad\x00" + error_secret})
        validate_failed = [
            r for r in self.lines()
            if r["type"] == "action"
            and r["event"] == "validate_failed"
        ]
        self.assertEqual(len(validate_failed), 2)
        self.assertEqual({r["data"]["kind"] for r in validate_failed},
                         {"open_url", "type"})
        self.assertTrue(all(r["data"]["reason"] for r in validate_failed))
        self.assertTrue(all(r["data"]["error_type"] == "ValueError"
                            for r in validate_failed))
        raw = self.raw()
        for leaked in (secret, pass_secret, error_secret):
            self.assertNotIn(leaked, raw)

        backend = SyntheticInputBackend()
        executor = ActionExecutor(backend, sleep=lambda s: None)
        delay = executor.execute(Action(
            "open_url",
            {"url": f"https://example.com/watch?v=1&token={secret}"},
            "p",
        ))
        self.assertGreaterEqual(delay, 0.0)
        backend.let_go()
        recs = self.lines()
        starts = [r for r in recs
                  if r["type"] == "action"
                  and r["event"] == "action_start"]
        ends = [r for r in recs
                if r["type"] == "action"
                and r["event"] == "action_end"]
        self.assertTrue(starts)
        self.assertTrue(ends)
        end = ends[-1]
        self.assertEqual(end["data"]["kind"], "open_url")
        self.assertEqual(end["data"]["backend"], "synthetic")
        self.assertEqual(end["data"]["status"], "ok")
        self.assertGreaterEqual(end["data"]["duration_ms"], 0.0)
        self.assertIn("delay_s", end["data"])
        self.assertFalse(end["data"]["preempted"])
        self.assertEqual(starts[-1]["data"]["args"]["url"],
                         "https://example.com/watch?v=1&token=[redacted]")
        cleanup_events = {
            r["event"] for r in recs
            if r["type"] == "action"
            and r["component"] == "input_backend"
        }
        self.assertIn("release_all", cleanup_events)
        self.assertIn("let_go", cleanup_events)

        class FailingBackend:
            name = "failing"

            def click(self, x, y):
                raise RuntimeError(
                    f"boom Authorization: Bearer {error_secret}")

            def release_all(self):
                return []

        failing_executor = ActionExecutor(
            FailingBackend(), sleep=lambda s: None)
        with self.assertRaises(RuntimeError):
            failing_executor.execute(Action("click", {"x": 1, "y": 2}, "p"))
        recs = self.lines()
        err_end = [
            r for r in recs
            if r["type"] == "action"
            and r["event"] == "action_end"
            and r["data"]["status"] == "error"
        ][-1]
        self.assertIn("[redacted]", err_end["data"]["error"])
        self.assertNotIn(error_secret, err_end["data"]["error"])
        self.assertTrue(any(
            r["event"] == "release_input" for r in recs
            if r["type"] == "action"))
        raw = self.raw()
        self.assertNotIn(secret, raw)
        self.assertNotIn(pass_secret, raw)
        self.assertNotIn(error_secret, raw)

        import openskydive.input_backends as ib
        launched = []
        with mock.patch.object(
                ib.shutil, "which",
                side_effect=lambda name: ("/usr/bin/chromium"
                                          if name == "chromium" else None)), \
             mock.patch.object(
                ib.subprocess, "Popen",
                side_effect=lambda *a, **kw: launched.append((a, kw))):
            ib._open_url(f"https://example.com/path?token={secret}")
        self.assertEqual(len(launched), 1)
        recs = self.lines()
        selected = [r for r in recs
                      if r["type"] == "action"
                      and r["event"] == "browser_selected"]
        self.assertTrue(selected)
        self.assertEqual(selected[-1]["data"]["method"], "chrome_binary")
        self.assertEqual(selected[-1]["data"]["binary"], "/usr/bin/chromium")
        self.assertTrue(any(
            r["event"] == "open_url_launched" for r in recs
            if r["type"] == "action"))
        self.assertNotIn(secret, self.raw())

        with mock.patch.object(
                ib.shutil, "which",
                side_effect=lambda name: ("/usr/bin/xdg-open"
                                          if name == "xdg-open" else None)), \
             mock.patch.object(
                ib.subprocess, "Popen",
                side_effect=lambda *a, **kw: None):
            ib._open_url("https://example.com/path")
        recs = self.lines()
        fallbacks = [r for r in recs
                     if r["type"] == "action"
                     and r["event"] == "browser_fallback"]
        self.assertTrue(fallbacks)
        self.assertEqual(fallbacks[-1]["data"]["stage"], "xdg-open")
        selected2 = [r for r in recs
                     if r["type"] == "action"
                     and r["event"] == "browser_selected"]
        self.assertEqual(selected2[-1]["data"]["method"], "xdg-open")

    # -- Mock / wrappers / local providers -------------------------------
    def test_mock_fallback_realtime_and_d1_logging_sanitized(self):
        self.configure(log_bodies=True)
        mock_provider = MockProvider()
        mock_provider.plan("click at 1,2", FRAME, [])
        recs = self.lines()
        mock_mc = [
            r for r in recs
            if r["type"] == "model_call"
            and r["component"] == "provider.mock"
        ]
        self.assertTrue(mock_mc)
        self.assertEqual(mock_mc[-1]["data"]["backend"], "mock")
        self.assertEqual(mock_mc[-1]["data"]["extra"]["mock"], True)
        self.assertEqual(mock_mc[-1]["data"]["extra"]["demo"], True)
        self.assertTrue(mock_mc[-1]["data"]["response"]["actions"])

        class Boom:
            name = "boom"

            def plan(self, instruction, frame, history):
                raise RuntimeError("provider down sk-fallbacksecret-123456")

        fallback = FallbackProvider([Boom(), MockProvider()])
        fallback.plan("click at 3,4", FRAME, [])
        recs = self.lines()
        provider_events = [
            r for r in recs
            if r["type"] == "provider"
            and r["component"] == "provider.fallback"
        ]
        self.assertTrue(any(r["event"] == "fallback_error"
                            for r in provider_events))
        selected = next(r for r in provider_events
                        if r["event"] == "fallback_selected")
        self.assertEqual(selected["data"]["chosen"], "mock")
        self.assertTrue(selected["data"]["fallback_used"])
        self.assertNotIn("sk-fallbacksecret-123456", self.raw())

        audio = b"\xff\xfe\x00\x01"
        realtime = RealtimeAudioProvider(transport=lambda events: [{
            "type": "response.output_item.added",
            "item": {"type": "function_call",
                     "arguments": '{"kind":"click","x":7,"y":8}'},
        }])
        realtime.plan_from_audio([audio], FRAME, [])
        recs = self.lines()
        rt_mc = [
            r for r in recs
            if r["type"] == "model_call"
            and r["component"] == "provider.realtime-audio"
        ]
        self.assertTrue(rt_mc)
        rt_data = rt_mc[-1]["data"]
        self.assertEqual(rt_data["response"]["actions"][0]["kind"],
                         "click")
        self.assertTrue(_find_omitted(rt_data["request"], None))
        self.assertNotIn("//4=", self.raw())

        d1_secret = "d1secret123456"
        d1 = D1OmniProvider(
            url=f"http://127.0.0.1:1/v1/systemone?token={d1_secret}",
            transport=lambda payload: {"answers": {
                "region": "middle-center",
                "present": {"noul": 0.9},
                "done": {"noul": 0.1},
            }},
        )
        acts = d1.plan("click the button", FRAME, [])
        self.assertEqual(acts[0].kind, "click")
        recs = self.lines()
        d1_mc = [
            r for r in recs
            if r["type"] == "model_call"
            and r["component"] == "provider.d1-omni"
        ]
        self.assertTrue(d1_mc)
        d1_data = d1_mc[-1]["data"]
        self.assertEqual(d1_data["response"]["answers"]["region"],
                         "middle-center")
        self.assertTrue(_find_omitted(d1_data["request"], "image/"))
        raw = self.raw()
        self.assertNotIn(d1_secret, raw)
        self.assertNotIn("data:image", raw)
        self.assertNotIn("data:audio", raw)

    # -- bodies-off mode -------------------------------------------------
    def test_bodies_off_hides_prompt_and_response_text_but_keeps_metadata(self):
        self.configure(log_bodies=False)
        self.assertFalse(self.state.bodies)

        provider = OpenAICompatibleProvider(
            "k",
            model="bodies-model",
            transport=lambda payload: {
                "choices": [{"message": {"content":
                    '{"actions": [], "marker": "UNIQUE_BODIES_OFF_REPLY"}'}}]
            },
            stream=False,
        )
        provider.plan("UNIQUE_BODIES_OFF_PROMPT", FRAME, [])
        verifier = OpenAICompatibleVerifier(
            "k",
            model="bodies-verifier",
            transport=lambda payload: {
                "choices": [{"message": {"content": json.dumps({
                    "verified": True,
                    "reason": "UNIQUE_BODIES_OFF_VERIFY_REPLY",
                    "confidence": 0.7,
                })}}]
            },
        )
        verifier.verify("UNIQUE_BODIES_OFF_VERIFY_PROMPT", frame=FRAME)

        recs = [r for r in self.lines() if r["type"] == "model_call"]
        self.assertEqual(len(recs), 2)
        provider_rec = recs[0]
        self.assertEqual(provider_rec["data"]["model"], "bodies-model")
        self.assertNotIn("request", provider_rec["data"])
        self.assertNotIn("response", provider_rec["data"])
        self.assertIn("request_meta", provider_rec["data"])
        self.assertIn("response_meta", provider_rec["data"])
        self.assertGreaterEqual(
            provider_rec["data"]["request_meta"]["message_count"], 1)
        self.assertEqual(provider_rec["data"]["request_meta"]["roles"][0],
                         "system")
        self.assertEqual(provider_rec["data"]["response_meta"]["type"],
                         "dict")
        self.assertIn("duration_ms", provider_rec["data"])
        self.assertEqual(provider_rec["data"]["status"], "ok")

        verifier_rec = recs[1]
        self.assertEqual(verifier_rec["data"]["model"], "bodies-verifier")
        self.assertNotIn("request", verifier_rec["data"])
        self.assertNotIn("response", verifier_rec["data"])
        self.assertIn("request_meta", verifier_rec["data"])
        self.assertIn("response_meta", verifier_rec["data"])
        self.assertIn("duration_ms", verifier_rec["data"])

        raw = self.raw()
        for hidden in (
            "UNIQUE_BODIES_OFF_PROMPT",
            "UNIQUE_BODIES_OFF_REPLY",
            "UNIQUE_BODIES_OFF_VERIFY_PROMPT",
            "UNIQUE_BODIES_OFF_VERIFY_REPLY",
            "data:image",
        ):
            self.assertNotIn(hidden, raw)

        heuristic = HeuristicVerifier()
        heuristic.verify(
            "UNIQUE_BODIES_OFF_HEURISTIC",
            result_events=[
                {"kind": "executed", "text": "click"},
                {"kind": "planner-done", "text": "done"},
            ],
        )
        decisions = [r for r in self.lines()
                     if r["type"] == "decision"]
        self.assertTrue(decisions)
        d = decisions[-1]["data"]
        for key in ("questions", "state", "answers"):
            self.assertNotIn(key, d)
            self.assertIn(key + "_meta", d)
        self.assertEqual(d["backend"], "heuristic")
        self.assertNotIn("UNIQUE_BODIES_OFF_HEURISTIC", self.raw())


if __name__ == "__main__":
    unittest.main()
