import asyncio
import json
import os
import socket
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from openskydive.decide import (
    DecisionError,
    MalformedDecisionError,
    Question,
    addressed_to_agent,
    risk,
    target,
)
from openskydive.ollaya import OllayaDecider


def run(coro):
    return asyncio.run(coro)


class QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class FakeOllayaServer:
    """Tiny local HTTP shim for exercising the real urllib transport."""

    def __init__(self, status=200, body=None, delay=0.0):
        self.status = status
        self.body = body if body is not None else {}
        self.delay = delay
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {
                            key.lower(): value for key, value in self.headers.items()
                        },
                        "body": raw,
                    }
                )
                if outer.delay:
                    time.sleep(outer.delay)
                body = outer.body
                if isinstance(body, (dict, list)):
                    body = json.dumps(body).encode("utf-8")
                elif isinstance(body, str):
                    body = body.encode("utf-8")
                try:
                    self.send_response(outer.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, format, *args):
                pass

        self._server = QuietHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class TestOllayaDecider(unittest.TestCase):
    def questions(self):
        return [addressed_to_agent(), target(["Cancel", "Save"]), risk(5)]

    def good_response(self):
        return {
            "model": "laya:multilingual",
            "answers": {
                "addressed_to_agent": {"type": "noul", "noul": 0.9},
                "target": {
                    "type": "choice",
                    "choice": "Save",
                    "confidence": 0.8,
                    "probabilities": {"Save": 0.8, "Cancel": 0.2},
                },
                "risk": {
                    "type": "score",
                    "score": 2.5,
                    "confidence": 0.7,
                    "probabilities": {"low": 0.2, "moderate": 0.8},
                },
            },
        }

    def test_name_backend_and_model_settings(self):
        decider = OllayaDecider(model="laya:multilingual")
        self.assertEqual(decider.name, "ollaya-decider")
        self.assertEqual(decider.backend, "ollaya:laya:multilingual")
        decider = OllayaDecider(model="decima:small")
        self.assertEqual(decider.backend, "ollaya:decima:small")

    def test_payload_mapping_and_response_parsing(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return self.good_response()

        decider = OllayaDecider(
            model="laya:multilingual",
            transport=transport,
        )
        answers = run(
            decider.decide(
                self.questions(),
                text="Please save the report",
                state={"step": 2},
            )
        )
        payload = captured["payload"]
        self.assertEqual(payload["model"], "laya:multilingual")
        self.assertEqual(
            payload["state"],
            {"text": "Please save the report", "state": {"step": 2}},
        )
        self.assertEqual(
            list(payload["questions"]),
            ["addressed_to_agent", "target", "risk"],
        )
        noul = payload["questions"]["addressed_to_agent"]
        self.assertEqual(noul["type"], "noul")
        self.assertEqual(noul["instructions"], addressed_to_agent().instructions)
        self.assertNotIn("criteria", noul)
        choice = payload["questions"]["target"]
        self.assertEqual(choice["type"], "choice")
        self.assertEqual(choice["instructions"], target(["Cancel", "Save"]).instructions)
        self.assertEqual(choice["criteria"], ["Cancel", "Save"])
        score = payload["questions"]["risk"]
        self.assertEqual(score["type"], "score")
        self.assertEqual(score["instructions"], risk(5).instructions)
        self.assertEqual(len(score["criteria"]), 5)
        self.assertEqual(score["criteria"][0], "not risky")
        self.assertEqual(score["criteria"][-1], "very high risk")
        self.assertNotIn("keep_alive", payload)

        self.assertEqual([a.name for a in answers], [q.name for q in self.questions()])
        self.assertEqual([a.kind for a in answers], ["predicate", "choice", "score"])
        self.assertEqual(answers[0].probability, 0.9)
        self.assertIsNone(answers[0].choice)
        self.assertEqual(answers[1].choice, "Save")
        # Option order from the question is preserved in the Answer dict.
        self.assertEqual(list(answers[1].probabilities), ["Cancel", "Save"])
        self.assertEqual(answers[1].probabilities, {"Cancel": 0.2, "Save": 0.8})
        self.assertEqual(answers[1].confidence, 0.8)
        self.assertEqual(answers[2].score, 2.5)
        self.assertEqual(answers[2].confidence, 0.7)
        self.assertEqual(answers[2].probabilities, {"low": 0.2, "moderate": 0.8})
        for answer in answers:
            self.assertEqual(answer.backend, "ollaya:laya:multilingual")
            self.assertGreaterEqual(answer.latency_ms, 0.0)

    def test_generic_score_criteria_and_missing_optional_fields(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {
                "answers": {
                    "quality": {"type": "score", "score": 1.2},
                    "target": {"type": "choice", "choice": "save"},
                }
            }

        questions = [
            Question("quality", "score", "How good is it?", levels=3),
            target(["Cancel", "Save"]),
        ]
        answers = run(OllayaDecider(transport=transport).decide(questions))
        self.assertEqual(
            captured["payload"]["questions"]["quality"]["criteria"],
            ["0 of 2 (lowest)", "1 of 2", "2 of 2 (highest)"],
        )
        self.assertEqual(captured["payload"]["questions"]["target"]["criteria"], ["Cancel", "Save"])
        self.assertEqual(answers[0].score, 1.2)
        self.assertIsNone(answers[0].probabilities)
        self.assertIsNone(answers[0].confidence)
        # Unique case-insensitive fallback for a choice label.
        self.assertEqual(answers[1].choice, "Save")
        self.assertEqual(answers[1].probabilities, {"Cancel": 0.0, "Save": 1.0})

    def test_keep_alive_is_optional(self):
        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {"answers": {"addressed_to_agent": {"type": "noul", "noul": 0.5}}}

        decider = OllayaDecider(transport=transport, keep_alive="5m")
        run(decider.decide([addressed_to_agent()]))
        self.assertEqual(captured["payload"]["keep_alive"], "5m")

    def test_state_forms_and_compact_json_body(self):
        cases = [
            ("text_only", "Open the editor", None, "User says: Open the editor"),
            ("state_only", "", {"mode": "drive"}, {"mode": "drive"}),
            ("both", "Open", {"mode": "drive"}, {"text": "Open", "state": {"mode": "drive"}}),
            ("empty", "", None, ""),
        ]
        for label, text, state, expected in cases:
            with self.subTest(case=label):
                captured = {}

                def transport(payload, captured=captured):
                    captured["payload"] = payload
                    return {
                        "answers": {
                            "addressed_to_agent": {"type": "noul", "noul": 0.5}
                        }
                    }

                run(
                    OllayaDecider(transport=transport).decide(
                        [addressed_to_agent()], text=text, state=state
                    )
                )
                self.assertEqual(captured["payload"]["state"], expected)

        response = {"answers": {"addressed_to_agent": {"type": "noul", "noul": 0.8}}}
        with FakeOllayaServer(body=response) as server:
            decider = OllayaDecider(base_url=server.base_url, api_key="")
            run(
                decider.decide(
                    [addressed_to_agent()],
                    text="Open",
                    state={"mode": "drive", "step": 2},
                )
            )
        raw = server.requests[0]["body"]
        parsed = json.loads(raw)
        expected = json.dumps(
            parsed, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertEqual(raw, expected)
        self.assertNotIn(b'": ', raw)

    def test_non_serializable_state_is_rejected_redacted(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {}

        decider = OllayaDecider(transport=transport)
        secret = object()
        with self.assertRaises(DecisionError) as ctx:
            run(
                decider.decide(
                    [addressed_to_agent()],
                    text="secret-state-text",
                    state={"bad": secret},
                )
            )
        self.assertEqual(called, [])
        message = str(ctx.exception)
        self.assertIn("JSON-serializable", message)
        self.assertNotIn("secret-state-text", message)
        self.assertNotIn("object at 0x", message)

        with self.assertRaises(DecisionError):
            run(
                decider.decide(
                    [addressed_to_agent()],
                    state={"bad": float("nan")},
                )
            )
        self.assertEqual(called, [])

    def test_images_raise_clear_text_only_error(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {}

        decider = OllayaDecider(transport=transport)
        with self.assertRaises(DecisionError) as ctx:
            run(decider.decide([addressed_to_agent()], text="x", images=[object()]))
        self.assertIn("text-only", str(ctx.exception))
        self.assertEqual(called, [])
        # Empty image list is fine.
        decider2 = OllayaDecider(
            transport=lambda payload: {
                "answers": {"addressed_to_agent": {"type": "noul", "noul": 0.5}}
            }
        )
        answers = run(decider2.decide([addressed_to_agent()], images=[]))
        self.assertEqual(answers[0].probability, 0.5)

    def test_small_choice_questions_handled_locally(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {"answers": {"addressed_to_agent": {"type": "noul", "noul": 0.6}}}

        decider = OllayaDecider(transport=transport)
        questions = [
            Question("empty", "choice", "Pick", options=[]),
            Question("single", "choice", "Pick", options=["Only"]),
            addressed_to_agent(),
        ]
        answers = run(decider.decide(questions, text="Open"))
        self.assertEqual(len(called), 1)
        self.assertEqual(list(called[0]["questions"]), ["addressed_to_agent"])
        self.assertEqual([a.name for a in answers], ["empty", "single", "addressed_to_agent"])
        self.assertIsNone(answers[0].choice)
        self.assertEqual(answers[0].probabilities, {})
        self.assertEqual(answers[1].choice, "Only")
        self.assertEqual(answers[1].probabilities, {"Only": 1.0})
        self.assertEqual(answers[1].confidence, 1.0)
        self.assertEqual(answers[2].probability, 0.6)
        for answer in answers:
            self.assertEqual(answer.backend, "ollaya:laya:multilingual")

        called.clear()
        answers = run(
            decider.decide(
                [Question("empty", "choice", "Pick", options=[])]
            )
        )
        self.assertEqual(called, [])
        self.assertIsNone(answers[0].choice)

    def test_choice_over_255_options_rejected_before_transport(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {}

        question = Question(
            "too_many", "choice", "Pick", options=[f"opt{i}" for i in range(256)]
        )
        with self.assertRaises(DecisionError) as ctx:
            run(OllayaDecider(transport=transport).decide([question]))
        self.assertIn("255", str(ctx.exception))
        self.assertEqual(called, [])

    def test_duplicate_question_names_rejected(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {}

        with self.assertRaises(DecisionError):
            run(
                OllayaDecider(transport=transport).decide(
                    [addressed_to_agent(), addressed_to_agent()]
                )
            )
        self.assertEqual(called, [])

    def test_empty_questions_skip_transport(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {}

        decider = OllayaDecider(transport=transport)
        self.assertEqual(run(decider.decide([])), [])
        self.assertEqual(run(decider.decide([], images=[object()])), [])
        self.assertEqual(called, [])

    def test_malformed_replies_raise_malformed_decision_error(self):
        def base():
            return self.good_response()

        def with_answer(name, value):
            response = base()
            response["answers"][name] = value
            return response

        def missing_answer(name):
            response = base()
            response["answers"].pop(name)
            return response

        bad_responses = [
            ("invalid_json", "not json"),
            ("non_object", []),
            ("missing_answers", {}),
            ("answers_list", {"answers": []}),
            ("missing_predicate", missing_answer("addressed_to_agent")),
            ("missing_choice", missing_answer("target")),
            ("missing_score", missing_answer("risk")),
            ("answer_not_object", with_answer("target", "Save")),
            (
                "wrong_type",
                with_answer("addressed_to_agent", {"type": "choice", "noul": 0.5}),
            ),
            ("missing_noul", with_answer("addressed_to_agent", {"type": "noul"})),
            (
                "noul_string",
                with_answer("addressed_to_agent", {"type": "noul", "noul": "high"}),
            ),
            (
                "noul_bool",
                with_answer("addressed_to_agent", {"type": "noul", "noul": True}),
            ),
            (
                "noul_none",
                with_answer("addressed_to_agent", {"type": "noul", "noul": None}),
            ),
            (
                "noul_nan",
                with_answer(
                    "addressed_to_agent", {"type": "noul", "noul": float("nan")}
                ),
            ),
            (
                "noul_inf",
                with_answer(
                    "addressed_to_agent", {"type": "noul", "noul": float("inf")}
                ),
            ),
            (
                "noul_over",
                with_answer("addressed_to_agent", {"type": "noul", "noul": 1.01}),
            ),
            (
                "noul_under",
                with_answer("addressed_to_agent", {"type": "noul", "noul": -0.01}),
            ),
            (
                "noul_huge_int",
                with_answer(
                    "addressed_to_agent", {"type": "noul", "noul": 10**400}
                ),
            ),
            (
                "choice_missing",
                with_answer(
                    "target",
                    {"type": "choice", "probabilities": {"Cancel": 0.5, "Save": 0.5}},
                ),
            ),
            (
                "choice_non_string",
                with_answer("target", {"type": "choice", "choice": 1}),
            ),
            (
                "choice_not_option",
                with_answer("target", {"type": "choice", "choice": "Delete"}),
            ),
            (
                "choice_bad_probabilities",
                with_answer(
                    "target",
                    {
                        "type": "choice",
                        "choice": "Save",
                        "probabilities": ["Save"],
                    },
                ),
            ),
            (
                "choice_probability_nan",
                with_answer(
                    "target",
                    {
                        "type": "choice",
                        "choice": "Save",
                        "probabilities": {"Save": float("nan"), "Cancel": 0.0},
                    },
                ),
            ),
            (
                "choice_probability_over",
                with_answer(
                    "target",
                    {
                        "type": "choice",
                        "choice": "Save",
                        "probabilities": {"Save": 1.2, "Cancel": 0.0},
                    },
                ),
            ),
            (
                "choice_probability_unknown_option",
                with_answer(
                    "target",
                    {
                        "type": "choice",
                        "choice": "Save",
                        "probabilities": {"Save": 0.8, "Other": 0.2},
                    },
                ),
            ),
            (
                "choice_confidence_bad",
                with_answer(
                    "target",
                    {"type": "choice", "choice": "Save", "confidence": "high"},
                ),
            ),
            (
                "choice_confidence_over",
                with_answer(
                    "target",
                    {"type": "choice", "choice": "Save", "confidence": 1.5},
                ),
            ),
            ("score_missing", with_answer("risk", {"type": "score"})),
            (
                "score_string",
                with_answer("risk", {"type": "score", "score": "3"}),
            ),
            (
                "score_nan",
                with_answer("risk", {"type": "score", "score": float("nan")}),
            ),
            (
                "score_huge_int",
                with_answer("risk", {"type": "score", "score": 10**400}),
            ),
            (
                "score_over",
                with_answer("risk", {"type": "score", "score": 4.1}),
            ),
            (
                "score_under",
                with_answer("risk", {"type": "score", "score": -0.1}),
            ),
            (
                "score_probabilities_bad",
                with_answer(
                    "risk",
                    {"type": "score", "score": 1, "probabilities": "x"},
                ),
            ),
            (
                "score_probability_bool",
                with_answer(
                    "risk",
                    {"type": "score", "score": 1, "probabilities": {"a": True}},
                ),
            ),
            (
                "score_confidence_bad",
                with_answer(
                    "risk",
                    {"type": "score", "score": 1, "confidence": -0.1},
                ),
            ),
        ]
        for label, response in bad_responses:
            with self.subTest(case=label):
                decider = OllayaDecider(
                    transport=lambda payload, response=response: response
                )
                with self.assertRaises(MalformedDecisionError) as ctx:
                    run(decider.decide(self.questions()))
                self.assertIsInstance(ctx.exception, DecisionError)

    def test_malformed_error_does_not_leak_reply_body_or_state(self):
        secret = "sk-secret-reply-body-12345"
        state_secret = "TOP-SECRET-STATE-TEXT"
        decider = OllayaDecider(
            transport=lambda payload: {
                "answers": {
                    "addressed_to_agent": {
                        "type": "noul",
                        "noul": secret,
                    }
                }
            }
        )
        with self.assertRaises(MalformedDecisionError) as ctx:
            run(
                decider.decide(
                    [addressed_to_agent()],
                    text=state_secret,
                )
            )
        message = str(ctx.exception)
        self.assertNotIn(secret, message)
        self.assertNotIn(state_secret, message)

    def test_transport_exceptions_wrapped_redacted(self):
        secret = "Bearer sk-secret-key-12345"
        state_secret = "secret utterance"
        exceptions = [
            TimeoutError(f"timeout {secret}"),
            urllib.error.URLError(f"dns failed {secret}"),
            OSError(f"network down {secret} {state_secret}"),
            RuntimeError(f"boom {secret} {state_secret}"),
        ]
        for exc in exceptions:
            with self.subTest(exc=type(exc).__name__):
                def boom(payload, exc=exc):
                    raise exc

                decider = OllayaDecider(api_key="sk-secret-key-12345", transport=boom)
                with self.assertRaises(DecisionError) as ctx:
                    run(
                        decider.decide(
                            [addressed_to_agent()], text=state_secret
                        )
                    )
                self.assertNotIsInstance(ctx.exception, MalformedDecisionError)
                message = str(ctx.exception)
                self.assertNotIn(secret, message)
                self.assertNotIn("sk-secret", message)
                self.assertNotIn(state_secret, message)

        def timeout_boom(payload):
            raise urllib.error.URLError(socket.timeout("timed out"))

        with self.assertRaises(DecisionError) as ctx:
            run(OllayaDecider(transport=timeout_boom).decide([addressed_to_agent()]))
        self.assertIn("timeout", str(ctx.exception))

    def test_async_transport_is_awaited(self):
        async def transport(payload):
            await asyncio.sleep(0)
            return {
                "answers": {"addressed_to_agent": {"type": "noul", "noul": 0.75}}
            }

        answers = run(
            OllayaDecider(transport=transport).decide([addressed_to_agent()])
        )
        self.assertEqual(answers[0].probability, 0.75)

    def test_never_pulls_or_spawns_subprocess(self):
        with mock.patch("subprocess.run") as run_mock, mock.patch(
            "subprocess.Popen"
        ) as popen_mock, mock.patch("subprocess.call") as call_mock:
            decider = OllayaDecider(
                transport=lambda payload: {
                    "answers": {
                        "addressed_to_agent": {"type": "noul", "noul": 0.5}
                    }
                }
            )
            run(decider.decide([addressed_to_agent()], text="Open"))
        run_mock.assert_not_called()
        popen_mock.assert_not_called()
        call_mock.assert_not_called()


class TestOllayaHttp(unittest.TestCase):
    def test_posts_to_decide_with_auth_only_when_key(self):
        response = {
            "model": "decima:small",
            "answers": {"addressed_to_agent": {"type": "noul", "noul": 0.9}},
        }
        with FakeOllayaServer(body=response) as server:
            decider = OllayaDecider(
                model="decima:small",
                base_url=server.base_url,
                api_key="sk-ollaya-secret",
                timeout=2.0,
            )
            answers = run(
                decider.decide(
                    [addressed_to_agent()],
                    text="Open the editor",
                    state={"mode": "drive"},
                )
            )
            self.assertEqual(len(server.requests), 1)
            request = server.requests[0]
            self.assertEqual(request["path"], "/api/decide")
            self.assertIn("application/json", request["headers"]["content-type"])
            self.assertEqual(
                request["headers"].get("authorization"), "Bearer sk-ollaya-secret"
            )
            payload = json.loads(request["body"])
            self.assertEqual(payload["model"], "decima:small")
            self.assertEqual(
                payload["state"],
                {"text": "Open the editor", "state": {"mode": "drive"}},
            )
            self.assertEqual(answers[0].probability, 0.9)
            self.assertEqual(answers[0].backend, "ollaya:decima:small")

            no_key = OllayaDecider(
                base_url=server.base_url, api_key="", timeout=2.0
            )
            run(no_key.decide([addressed_to_agent()], text="Open"))
            self.assertEqual(len(server.requests), 2)
            self.assertNotIn("authorization", server.requests[1]["headers"])

    def test_http_error_codes_are_redacted(self):
        cases = [
            (404, "MODEL_NOT_FOUND"),
            (503, "QUEUE_FULL"),
            (409, "OPERATION_IN_PROGRESS"),
            (500, "MODEL_LOAD_FAILED"),
            (422, "INVALID_REQUEST"),
            (413, "REQUEST_TOO_LARGE"),
        ]
        state_secret = "TOP-SECRET-UTTERANCE"
        key_secret = "sk-ollaya-key-secret"
        for status, code in cases:
            with self.subTest(status=status, code=code):
                body = {
                    "error": f"failed for {state_secret}",
                    "code": code,
                    "detail": f"Bearer {key_secret} {state_secret}",
                }
                server = FakeOllayaServer(status=status, body=body)
                with server:
                    decider = OllayaDecider(
                        base_url=server.base_url,
                        api_key=key_secret,
                        timeout=2.0,
                    )
                    with self.assertRaises(DecisionError) as ctx:
                        run(
                            decider.decide(
                                [addressed_to_agent()], text=state_secret
                            )
                        )
                self.assertNotIsInstance(ctx.exception, MalformedDecisionError)
                message = str(ctx.exception)
                self.assertIn(f"HTTP {status}", message)
                self.assertIn(code, message)
                self.assertNotIn(state_secret, message)
                self.assertNotIn(key_secret, message)
                self.assertNotIn("detail", message)

    def test_http_error_plain_body_still_redacted(self):
        server = FakeOllayaServer(status=500, body="internal secret text")
        with server:
            decider = OllayaDecider(base_url=server.base_url, timeout=2.0)
            with self.assertRaises(DecisionError) as ctx:
                run(decider.decide([addressed_to_agent()], text="Open"))
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertNotIn("internal secret text", str(ctx.exception))

    def test_http_timeout_maps_to_decision_error(self):
        response = {"answers": {"addressed_to_agent": {"type": "noul", "noul": 0.5}}}
        with FakeOllayaServer(body=response, delay=0.4) as server:
            decider = OllayaDecider(base_url=server.base_url, timeout=0.05)
            start = time.perf_counter()
            with self.assertRaises(DecisionError) as ctx:
                run(decider.decide([addressed_to_agent()], text="secret utterance"))
            elapsed = time.perf_counter() - start
        self.assertIn("timeout", str(ctx.exception))
        self.assertNotIn("secret utterance", str(ctx.exception))
        self.assertLess(elapsed, 0.35)


class TestOllayaEnvironment(unittest.TestCase):
    def test_defaults_and_env_overrides(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            decider = OllayaDecider()
            self.assertEqual(decider.model, "laya:multilingual")
            self.assertEqual(decider.base_url, "http://127.0.0.1:11435")
            self.assertEqual(decider.timeout, 3.0)
            self.assertEqual(decider.api_key, "")

        env = {
            "OPENSKYDIVE_OLLAYA_MODEL": "decima:small",
            "OPENSKYDIVE_OLLAYA_URL": "http://127.0.0.1:9999/",
            "OPENSKYDIVE_OLLAYA_TIMEOUT": "1.5",
            "OLLAYA_API_KEY": "  ollaya-key  ",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            decider = OllayaDecider()
            self.assertEqual(decider.model, "decima:small")
            self.assertEqual(decider.base_url, "http://127.0.0.1:9999")
            self.assertEqual(decider.timeout, 1.5)
            self.assertEqual(decider.api_key, "ollaya-key")
            self.assertEqual(decider.backend, "ollaya:decima:small")

        for raw in ("", "abc", "0", "-1", "nan", "inf"):
            with self.subTest(timeout=raw):
                with mock.patch.dict(
                    os.environ, {"OPENSKYDIVE_OLLAYA_TIMEOUT": raw}, clear=True
                ):
                    self.assertEqual(OllayaDecider().timeout, 3.0)

        with mock.patch.dict(os.environ, env, clear=True):
            decider = OllayaDecider(
                model="laya:multilingual",
                base_url="http://127.0.0.1:1234/",
                timeout=2.0,
                api_key="",
            )
            self.assertEqual(decider.model, "laya:multilingual")
            self.assertEqual(decider.base_url, "http://127.0.0.1:1234")
            self.assertEqual(decider.timeout, 2.0)
            self.assertEqual(decider.api_key, "")

    def test_invalid_direct_settings_rejected(self):
        for kwargs in (
            {"model": ""},
            {"model": "laya multilingual"},
            {"timeout": 0},
            {"timeout": -1},
            {"timeout": True},
            {"timeout": float("inf")},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    OllayaDecider(**kwargs)



class TestOllayaHttpPolicy(unittest.TestCase):
    def test_non_loopback_and_credential_urls_rejected_redacted(self):
        state_secret = "TOP-SECRET-STATE-TEXT"
        key_secret = "sk-ollaya-key-secret-123"
        bad_urls = (
            "http://203.0.113.10:11435",
            "https://10.0.0.5:11435",
            "ws://127.0.0.1:11435",
            "http://127.0.0.1:99999",
            "127.0.0.1:11435",
            "http://bob:pwsecret123@127.0.0.1:11435"
            "?token=querysecret123456",
            "https://bob:pwsecret123@localhost:11435",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                decider = OllayaDecider(
                    base_url=url, api_key=key_secret, timeout=0.1
                )
                with mock.patch(
                    "openskydive.ollaya.urllib.request.urlopen",
                    side_effect=AssertionError("must not call urlopen"),
                ) as urlopen:
                    with self.assertRaises(DecisionError) as ctx:
                        run(
                            decider.decide(
                                [addressed_to_agent()],
                                text=state_secret,
                                state={"secret": state_secret},
                            )
                        )
                urlopen.assert_not_called()
                message = str(ctx.exception)
                self.assertIn("ollaya endpoint rejected", message)
                for leaked in (
                    "pwsecret123",
                    "querysecret123456",
                    "bob",
                    state_secret,
                    key_secret,
                    "203.0.113.10",
                    "10.0.0.5",
                ):
                    self.assertNotIn(leaked, message)

    def test_local_https_loopback_is_accepted(self):
        decider = OllayaDecider(
            base_url="https://127.0.0.1:11435", api_key="k", timeout=0.1
        )
        with mock.patch(
            "openskydive.ollaya.urllib.request.urlopen",
            side_effect=OSError("connection refused"),
        ) as urlopen:
            with self.assertRaises(DecisionError) as ctx:
                run(decider.decide([addressed_to_agent()], text="Open"))
        self.assertTrue(urlopen.called)
        message = str(ctx.exception)
        self.assertIn("ollaya request failed", message)
        self.assertNotIn("endpoint rejected", message)


if __name__ == "__main__":
    unittest.main()
