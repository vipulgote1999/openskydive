import asyncio
import json
import os
import unittest
from unittest import mock

from openskydive.decide import (
    Answer,
    DecisionError,
    LocalDecider,
    OpenAICompatibleDecider,
    Question,
    addressed_to_agent,
    needs_replan,
    resolve_decider,
    risk,
    step_done,
    target,
)


def run(coro):
    return asyncio.run(coro)


class TestQuestions(unittest.TestCase):
    def test_builders(self):
        q = addressed_to_agent()
        self.assertEqual((q.name, q.kind), ("addressed_to_agent", "predicate"))
        q = step_done()
        self.assertEqual((q.name, q.kind), ("step_done", "predicate"))
        self.assertEqual(step_done().name, "step_done")
        q = needs_replan()
        self.assertEqual((q.name, q.kind), ("needs_replan", "predicate"))
        q = risk()
        self.assertEqual((q.name, q.kind, q.levels), ("risk", "score", 5))
        q = risk(7)
        self.assertEqual(q.levels, 7)
        q = target(["a", "b"])
        self.assertEqual((q.name, q.kind, q.options), ("target", "choice", ["a", "b"]))

    def test_validation(self):
        with self.assertRaises(ValueError):
            Question("x", "bogus", "instructions")
        with self.assertRaises(ValueError):
            Question("", "predicate", "instructions")
        with self.assertRaises(ValueError):
            Question("x", "predicate", "instructions", options=["a"])
        with self.assertRaises(ValueError):
            Question("x", "predicate", "instructions", levels=5)
        with self.assertRaises(ValueError):
            Question("x", "choice", "instructions", levels=3)
        with self.assertRaises(ValueError):
            Question("x", "choice", "instructions", options="a")
        with self.assertRaises(ValueError):
            Question("x", "choice", "instructions", options=["a", "a"])
        with self.assertRaises(ValueError):
            Question("x", "choice", "instructions", options=["a", " "])
        with self.assertRaises(ValueError):
            Question("x", "score", "instructions", options=["a"])
        for bad in (1, 11, 2.5, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                Question("x", "score", "instructions", levels=bad)
        # Empty/omitted choice options are representable and yield no choice.
        q = Question("target", "choice", "instructions", options=[])
        self.assertEqual(q.options, [])


class TestLocalDecider(unittest.TestCase):
    def decide(self, q, text="", **kwargs):
        return run(LocalDecider().decide([q], text=text, **kwargs))[0]

    def test_addressed_to_agent(self):
        self.assertEqual(self.decide(addressed_to_agent(), "Please open the settings").probability, 0.85)
        self.assertEqual(self.decide(addressed_to_agent(), "Could you click Save?").probability, 0.85)
        self.assertEqual(self.decide(addressed_to_agent(), "I told my friend about lunch").probability, 0.3)
        self.assertEqual(self.decide(addressed_to_agent(), "abre la ventana").probability, 0.85)
        self.assertEqual(self.decide(addressed_to_agent(), "ouvre le fichier").probability, 0.85)
        self.assertEqual(self.decide(addressed_to_agent(), "öffne das Fenster").probability, 0.85)

    def test_risk_risky_examples(self):
        examples = [
            "send the email",
            "submit the form",
            "delete all files",
            "remove the folder",
            "buy this item",
            "purchase the plan",
            "pay the invoice",
            "make a payment",
            "transfer money",
            "enter the password",
            "use these credentials",
            "log in to the site",
            "sign in now",
            "order now",
            "cancel subscription",
            "cancel my subscription",
            "unsubscribe me",
            "SEND IT",
            "envía el mensaje",
            "envoyer le fichier",
            "senden jetzt",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 4.0)
        self.assertEqual(self.decide(risk(3), "delete everything").score, 2.0)
        self.assertEqual(self.decide(risk(2), "delete everything").score, 1.0)

    def test_risk_mild_examples(self):
        examples = [
            "save the file",
            "download the report",
            "share the link",
            "install the app",
            "accept the terms",
            "allow access",
            "invite bob",
            "reply to the message",
            "close the window",
            "quit the app",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 2.0)
        # top = 1 for 2 levels -> max(1, top // 2) == 1
        self.assertEqual(self.decide(risk(2), "save it").score, 1.0)

    def test_risk_safe_examples_no_false_positives(self):
        examples = [
            "",
            "open the settings",
            "type hello world",
            "look at this postcard",
            "the payload is ready",
            "spending report for march",
            "consent form signed",
            "scroll down",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 0.0)

    def test_step_done(self):
        self.assertEqual(self.decide(step_done(), "").probability, 0.0)
        self.assertEqual(self.decide(step_done(), "   ").probability, 0.0)
        for text in ("Task complete", "done", "success!", "file opened", "item created", "saved", "message sent"):
            with self.subTest(text=text):
                self.assertEqual(self.decide(step_done(), text).probability, 0.65)
        self.assertEqual(self.decide(step_done(), "nothing happened yet").probability, 0.35)

    def test_needs_replan(self):
        for text in (
            "A dialog appeared",
            "Error: could not connect",
            "Login required",
            "permission denied",
            "modal blocking the page",
            "unexpected popup",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.decide(needs_replan(), text).probability, 0.7)
        self.assertEqual(self.decide(needs_replan(), "the page looks normal").probability, 0.2)

    def test_target(self):
        q = target(["Cancel", "Save"])
        a = self.decide(q, "Click the Save button")
        self.assertEqual(a.choice, "Save")
        self.assertEqual(a.probabilities, {"Cancel": 0.3, "Save": 0.7})
        self.assertAlmostEqual(sum(a.probabilities.values()), 1.0)

        # No mention: deterministic first option with a uniform distribution.
        a = self.decide(q, "click that thing")
        self.assertEqual(a.choice, "Cancel")
        self.assertEqual(a.probabilities, {"Cancel": 0.5, "Save": 0.5})

        # Prefer the longest mentioned option.
        a = self.decide(target(["Save", "Save as"]), "Choose Save as please")
        self.assertEqual(a.choice, "Save as")

        # Single option.
        a = self.decide(target(["Only"]), "click Only")
        self.assertEqual(a.choice, "Only")
        self.assertEqual(a.probabilities, {"Only": 1.0})

        # Empty options -> no choice.
        a = self.decide(Question("target", "choice", "pick one", options=[]), "anything")
        self.assertIsNone(a.choice)
        self.assertEqual(a.probabilities, {})

    def test_unknown_question_neutral(self):
        a = self.decide(Question("custom", "predicate", "is it?"), "whatever")
        self.assertEqual(a.probability, 0.5)
        a = self.decide(Question("custom", "score", "how much?", levels=4), "whatever")
        self.assertEqual(a.score, 2.0)
        a = self.decide(Question("custom", "choice", "which?", options=["x", "y", "z"]), "whatever")
        self.assertEqual(a.choice, "x")
        self.assertEqual(set(a.probabilities), {"x", "y", "z"})
        for value in a.probabilities.values():
            self.assertAlmostEqual(value, 1.0 / 3)
        # Unknown score with omitted levels falls back to 5 / 2.
        a = self.decide(Question("custom", "score", "how much?"), "whatever")
        self.assertEqual(a.score, 2.5)

    def test_metadata_and_multiple_questions(self):
        questions = [addressed_to_agent(), risk(), step_done(), needs_replan()]
        answers = run(LocalDecider().decide(questions, text="Please open the dialog"))
        self.assertEqual([a.name for a in answers], [q.name for q in questions])
        self.assertEqual([a.kind for a in answers], [q.kind for q in questions])
        for a in answers:
            self.assertEqual(a.backend, "local")
            self.assertIsInstance(a, Answer)
            self.assertGreaterEqual(a.latency_ms, 0.0)
        self.assertEqual(len(run(LocalDecider().decide([]))), 0)


class TestOpenAICompatibleDecider(unittest.TestCase):
    def api_response(self, content):
        return {"choices": [{"message": {"content": content}}]}

    def questions(self):
        return [addressed_to_agent(), target(["Cancel", "Save"]), risk(5)]

    def test_request_and_completion_parsing(self):
        captured = {}
        content = json.dumps(
            {
                "answers": {
                    "addressed_to_agent": {"probability": 0.9},
                    "target": {"choice": "Save"},
                    "risk": {"score": 3},
                    "unknown_extra": {"probability": 0.1},
                }
            }
        )

        def transport(payload):
            captured["payload"] = payload
            return self.api_response(content)

        decider = OpenAICompatibleDecider(
            "test-key", base_url="http://example.invalid/v1", model="m1", transport=transport
        )
        answers = run(
            decider.decide(
                self.questions(),
                text="Please save the report",
                images=[object()],
                state={"step": 2},
            )
        )
        self.assertEqual(len(answers), 3)
        self.assertEqual(answers[0].probability, 0.9)
        self.assertEqual(answers[1].choice, "Save")
        self.assertEqual(answers[1].probabilities, {"Cancel": 0.0, "Save": 1.0})
        self.assertEqual(answers[2].score, 3.0)
        self.assertTrue(all(a.backend == "openai-compatible-decider" for a in answers))
        self.assertTrue(all(a.latency_ms >= 0.0 for a in answers))

        payload = captured["payload"]
        self.assertEqual(payload["model"], "m1")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["messages"][0]["role"], "system")
        user = payload["messages"][1]["content"]
        self.assertIn("Please save the report", user)
        self.assertIn('{"step": 2}', user)
        self.assertIn("Images available: 1", user)
        self.assertIn("Save", user)
        self.assertIn("addressed_to_agent", user)
        # Image objects themselves are not serialized into the request.
        self.assertNotIn("object at 0x", user)

    def test_direct_answers_object_and_case_insensitive_choice(self):
        decider = OpenAICompatibleDecider(
            "",
            transport=lambda payload: {
                "answers": {
                    "addressed_to_agent": 0.4,
                    "target": {"choice": "save"},
                    "risk": 3,
                }
            },
        )
        answers = run(decider.decide(self.questions(), text="t"))
        self.assertEqual(answers[0].probability, 0.4)
        self.assertEqual(answers[1].choice, "Save")
        self.assertEqual(answers[2].score, 3.0)

    def test_clamps_probabilities_and_scores(self):
        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "answers": {
                                        "addressed_to_agent": {"probability": 1.7},
                                        "target": {"choice": "Cancel"},
                                        "risk": {"score": 99},
                                    }
                                }
                            )
                        }
                    }
                ]
            },
        )
        answers = run(decider.decide(self.questions()))
        self.assertEqual(answers[0].probability, 1.0)
        self.assertEqual(answers[2].score, 4.0)

        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": -0.5},
                    "target": {"choice": "Cancel"},
                    "risk": {"score": -2},
                }
            },
        )
        answers = run(decider.decide(self.questions()))
        self.assertEqual(answers[0].probability, 0.0)
        self.assertEqual(answers[2].score, 0.0)

    def test_accepts_string_json_transport_and_fenced_content(self):
        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: json.dumps(
                {"answers": {"addressed_to_agent": {"probability": 0.5}}}
            ),
        )
        answers = run(decider.decide([addressed_to_agent()]))
        self.assertEqual(answers[0].probability, 0.5)

        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: self.api_response(
                '```json\n{"answers": {"addressed_to_agent": {"probability": 0.25}}}\n```'
            ),
        )
        answers = run(decider.decide([addressed_to_agent()]))
        self.assertEqual(answers[0].probability, 0.25)

    def test_invalid_json_and_malformed_responses_raise(self):
        bad_transports = [
            lambda payload: self.api_response("not json"),
            lambda payload: "not json at all",
            lambda payload: {"choices": []},
            lambda payload: {"choices": [{"message": {"content": "{\"nope\": 1}"}}]},
            lambda payload: {"answers": []},
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": "high"},
                    "target": {"choice": "Save"},
                    "risk": {"score": 1},
                }
            },
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": 0.5},
                    "target": {"choice": "NotAnOption"},
                    "risk": {"score": 1},
                }
            },
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": 0.5},
                    "target": {"choice": "Save"},
                    # missing risk answer for requested question
                }
            },
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": float("nan")},
                    "target": {"choice": "Save"},
                    "risk": {"score": 1},
                }
            },
        ]
        for transport in bad_transports:
            with self.subTest(transport=transport):
                decider = OpenAICompatibleDecider("key", transport=transport)
                with self.assertRaises(DecisionError):
                    run(decider.decide(self.questions()))

    def test_transport_exception_wrapped(self):
        def boom(payload):
            raise OSError("network down")

        decider = OpenAICompatibleDecider("key", transport=boom)
        with self.assertRaises(DecisionError):
            run(decider.decide([addressed_to_agent()]))

    def test_missing_api_key_without_transport(self):
        decider = OpenAICompatibleDecider("")
        with self.assertRaises(DecisionError) as ctx:
            run(decider.decide([addressed_to_agent()]))
        self.assertIsInstance(ctx.exception, ValueError)
        # No questions means no request, so no key is needed.
        self.assertEqual(run(decider.decide([])), [])

    def test_empty_questions_skips_transport(self):
        called = []

        def transport(payload):
            called.append(payload)
            return {"answers": {}}

        decider = OpenAICompatibleDecider("key", transport=transport)
        self.assertEqual(run(decider.decide([])), [])
        self.assertEqual(called, [])


class TestResolveDecider(unittest.TestCase):
    def test_none_off_local_unknown(self):
        self.assertIsNone(resolve_decider(None))
        self.assertIsNone(resolve_decider("off"))
        self.assertIsNone(resolve_decider("  OFF  "))
        self.assertIsInstance(resolve_decider("local"), LocalDecider)
        with self.assertRaises(ValueError):
            resolve_decider("bogus")
        with self.assertRaises(ValueError):
            resolve_decider("")
        with self.assertRaises(ValueError):
            resolve_decider("   ")

    def test_openai_compatible_env_and_model_override(self):
        env = {
            "OPENAI_API_KEY": "sk-test",
            "OPENAI_BASE_URL": "https://llm.example/v1",
            "OPENAI_MODEL": "env-model",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            d = resolve_decider("openai-compatible")
            self.assertIsInstance(d, OpenAICompatibleDecider)
            self.assertEqual(d.api_key, "sk-test")
            self.assertEqual(d.base_url, "https://llm.example/v1")
            self.assertEqual(d.model, "env-model")

            d = resolve_decider("openai-compatible:override-model")
            self.assertEqual(d.model, "override-model")
            self.assertEqual(d.api_key, "sk-test")

    def test_openai_compatible_defaults(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            d = resolve_decider("openai-compatible")
            self.assertEqual(d.base_url, "https://api.openai.com/v1")
            self.assertEqual(d.model, "gpt-4o-mini")

    def test_openai_compatible_missing_key_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                resolve_decider("openai-compatible")


if __name__ == "__main__":
    unittest.main()
