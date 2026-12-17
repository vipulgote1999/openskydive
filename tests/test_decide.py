import asyncio
import json
import os
import unittest
from unittest import mock

from openskydive.decide import (
    Answer,
    DecisionError,
    LocalDecider,
    MalformedDecisionError,
    OpenAICompatibleDecider,
    Question,
    addressed_to_agent,
    intent_complete,
    needs_replan,
    resolve_decider,
    risk,
    safety_risk,
    step_done,
    target,
)


def run(coro):
    return asyncio.run(coro)


class TestQuestions(unittest.TestCase):
    def test_builders(self):
        q = addressed_to_agent()
        self.assertEqual((q.name, q.kind), ("addressed_to_agent", "predicate"))
        q = intent_complete()
        self.assertEqual((q.name, q.kind), ("intent_complete", "predicate"))
        self.assertIn("complete", q.instructions)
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
            "type café résumé naïve",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 0.0)

    def test_risk_more_languages(self):
        examples = [
            "invia la mail",
            "cancella il file",
            "acquista ora",
            "svuota il cestino",
            "verwijder het bestand",
            "stuur de mail",
            "betaal de rekening",
            "wyślij maila",
            "usuń plik",
            "zapłać teraz",
            "dosyayı sil",
            "e-postayı gönder",
            "faturayı öde",
            "SİL",
            "надішли лист",
            "видали файл",
            "оплати рахунок",
            "kirim email",
            "hapus file",
            "bayar sekarang",
            "gửi email",
            "xóa tệp",
            "mua ngay",
            "thanh toán hóa đơn",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 4.0)

    def test_risk_more_languages_safe_counterexamples(self):
        examples = [
            "mùa hè năm nay",
            "trời mưa to",
            "múa rất đẹp",
            "Il pagò ieri",
            "ordina per data",
            "dosyayı açtım",
            "ödev yaptım",
            "kiriman sudah tiba",
            "pesan saya",
            "wiskunde is leuk",
            "plaats het hier",
            "las balas",
            "відповідь була",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 0.0)

    def test_risk_format_characters_are_dropped(self):
        hidden_chars = [
            "\u0600",  # ARABIC NUMBER SIGN
            "\U00013430",  # EGYPTIAN HIEROGLYPH VERTICAL JOINER
            "\U000110bd",  # KAITHI NUMBER SIGN
            "\ufff9",  # INTERLINEAR ANNOTATION ANCHOR
            "\U000E0001",  # LANGUAGE TAG
            "\U000E0041",  # TAG LATIN CAPITAL LETTER A
            "\u200b",  # ZERO WIDTH SPACE
            "\u200d",  # ZERO WIDTH JOINER
            "\ufeff",  # ZERO WIDTH NO-BREAK SPACE / BOM
            "\u00ad",  # SOFT HYPHEN
        ]
        for hidden in hidden_chars:
            with self.subTest(codepoint=hex(ord(hidden))):
                self.assertEqual(self.decide(risk(5), "Se" + hidden + "nd").score, 4.0)
        # Format characters inside joined multilingual words are dropped too.
        self.assertEqual(self.decide(risk(5), "usu\u200bń plik").score, 4.0)

    def test_risk_underscore_and_hyphen_joined_words(self):
        risky = [
            "send_button",
            "btn_delete",
            "Delete_All",
            "pay_now",
            "submit_form",
            "Sign-in",
            "Sign-In to continue",
            "Log-in",
        ]
        for text in risky:
            with self.subTest(text=text):
                self.assertEqual(self.decide(risk(5), text).score, 4.0)
        benign = [
            "payload_size",
            "sender_name",
            "postal_code",
            "Design-in",
            "Plug-in",
        ]
        for text in benign:
            with self.subTest(text=text):
                self.assertLess(self.decide(risk(5), text).score, 4.0)

    def test_intent_complete(self):
        self.assertEqual(self.decide(intent_complete(), "").probability, 0.0)
        self.assertEqual(self.decide(intent_complete(), "   ").probability, 0.0)
        # Clear imperatives with an object (with or without terminal punctuation).
        for text in (
            "open editor",
            "click the save button",
            "Open the editor",
            "Could you click Save?",
            "open editor and type hello",
        ):
            with self.subTest(text=text):
                self.assertGreaterEqual(
                    self.decide(intent_complete(), text).probability, 0.5
                )
        # Trailing connectors/articles/fillers and self-corrections stay low.
        for text in (
            "open the",
            "click the save button and",
            "type hello to",
            "open editor, actually wait",
            "open editor and",
            "scroll down or",
            "could you",
            "please click",
        ):
            with self.subTest(text=text):
                self.assertLess(
                    self.decide(intent_complete(), text).probability, 0.5
                )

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


class TestSafetyRiskFailClosed(unittest.TestCase):
    def test_valid_risk_scores_ask_only_when_high(self):
        class FakeDecider:
            async def decide(self, questions, *, text="", **kwargs):
                self.question = questions[0]
                return [Answer(name="risk", kind="score", score=4.0,
                               backend="fake")]

        decider = FakeDecider()
        needs, reason = run(safety_risk(decider, "delete everything"))
        self.assertTrue(needs)
        self.assertIn("risk", reason)
        self.assertEqual((decider.question.name, decider.question.kind),
                         ("risk", "score"))

        class LowDecider:
            async def decide(self, questions, *, text="", **kwargs):
                return [Answer(name="risk", kind="score", score=0.0,
                               backend="fake")]

        self.assertEqual(
            run(safety_risk(LowDecider(), "open the settings page")),
            (False, ""))
        self.assertEqual(run(safety_risk(None, "anything")), (False, ""))
        # LocalDecider agrees on high-risk vs harmless text.
        self.assertTrue(
            run(safety_risk(LocalDecider(), "delete all files immediately"))[0])
        self.assertFalse(
            run(safety_risk(LocalDecider(), "open the settings page"))[0])

    def test_malformed_or_failing_decider_fails_closed(self):
        class StaticDecider:
            def __init__(self, answers):
                self.answers = answers

            async def decide(self, questions, *, text="", **kwargs):
                return self.answers

        class RaisingDecider:
            def __init__(self, exc):
                self.exc = exc

            async def decide(self, questions, *, text="", **kwargs):
                raise self.exc

        bad_replies = [
            None,
            "not a list",
            [],
            [Answer(name="other", kind="score", score=4.0)],
            [Answer(name="risk", kind="predicate", probability=1.0)],
            [Answer(name="risk", kind="score", score=None)],
            [Answer(name="risk", kind="score", score="high")],
            [Answer(name="risk", kind="score", score=True)],
            [Answer(name="risk", kind="score", score=float("nan"))],
            [Answer(name="risk", kind="score", score=float("inf"))],
            [Answer(name="risk", kind="score", score=5.0)],
            [Answer(name="risk", kind="score", score=-1.0)],
            [Answer(name="risk", kind="score", score=4.0),
             Answer(name="risk", kind="score", score=1.0)],
            {"unexpected": 1},
            {"risk": {"score": "bad"}},
        ]
        for reply in bad_replies:
            with self.subTest(reply=reply):
                needs, reason = run(
                    safety_risk(StaticDecider(reply), "anything"))
                self.assertTrue(needs)
                self.assertIn("needs review", reason)
        for exc in (MalformedDecisionError("bad payload sk-secret"),
                    DecisionError("network down"),
                    RuntimeError("secret-token")):
            with self.subTest(exc=type(exc).__name__):
                needs, reason = run(
                    safety_risk(RaisingDecider(exc), "delete files"))
                self.assertTrue(needs)
                self.assertIn("needs review", reason)
                self.assertNotIn("secret", reason)
                self.assertNotIn("token", reason)
        with self.assertRaises(ValueError):
            run(safety_risk(StaticDecider([]), "x", levels=1))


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
        # Non-Claude models keep the deterministic temperature=0.
        self.assertEqual(payload["temperature"], 0)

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
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": 10**400},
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

    def test_malformed_replies_raise_malformed_subclass(self):
        bad_transports = [
            lambda payload: self.api_response("not json"),
            lambda payload: "not json at all",
            lambda payload: {"choices": []},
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
                }
            },
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": float("nan")},
                    "target": {"choice": "Save"},
                    "risk": {"score": 1},
                }
            },
            lambda payload: {
                "answers": {
                    "addressed_to_agent": {"probability": 10**400},
                    "target": {"choice": "Save"},
                    "risk": {"score": 1},
                }
            },
        ]
        for transport in bad_transports:
            with self.subTest(transport=transport):
                decider = OpenAICompatibleDecider("key", transport=transport)
                with self.assertRaises(MalformedDecisionError) as ctx:
                    run(decider.decide(self.questions()))
                # Backward compatibility: still a DecisionError.
                self.assertIsInstance(ctx.exception, DecisionError)
        self.assertTrue(issubclass(MalformedDecisionError, DecisionError))

    def test_huge_integer_overflow_is_malformed_not_raw_overflow(self):
        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: {
                "answers": {"addressed_to_agent": {"probability": 10**400}}
            },
        )
        with self.assertRaises(MalformedDecisionError) as ctx:
            run(decider.decide([addressed_to_agent()]))
        self.assertNotIn("Traceback", str(ctx.exception))

    def test_backend_property_includes_model(self):
        decider = OpenAICompatibleDecider("key", model="m1")
        self.assertEqual(decider.name, "openai-compatible-decider")
        self.assertEqual(decider.backend, "openai-compatible:m1")

    def test_malformed_error_does_not_leak_reply_body(self):
        secret = "sk-secret-reply-body-12345"
        decider = OpenAICompatibleDecider(
            "key",
            transport=lambda payload: self.api_response(
                json.dumps({"answers": {"addressed_to_agent": {"probability": secret}}})
            ),
        )
        with self.assertRaises(MalformedDecisionError) as ctx:
            run(decider.decide([addressed_to_agent()]))
        self.assertNotIn(secret, str(ctx.exception))

    def test_transport_exception_wrapped(self):
        def boom(payload):
            raise OSError("network down")

        decider = OpenAICompatibleDecider("key", transport=boom)
        with self.assertRaises(DecisionError) as ctx:
            run(decider.decide([addressed_to_agent()]))
        self.assertNotIsInstance(ctx.exception, MalformedDecisionError)

    def test_claude_and_anthropic_models_omit_temperature(self):
        claude_models = [
            "claude-3-5-sonnet",
            "Claude-Opus-4",
            "anthropic/claude-sonnet-4",
            "ANTHROPIC-CLAUDE-3",
        ]
        for model in claude_models:
            with self.subTest(model=model):
                captured = {}

                def transport(payload, captured=captured):
                    captured["payload"] = payload
                    return {
                        "answers": {
                            "addressed_to_agent": {"probability": 0.5},
                        }
                    }

                decider = OpenAICompatibleDecider(
                    "key", model=model, transport=transport
                )
                run(decider.decide([addressed_to_agent()]))
                self.assertNotIn("temperature", captured["payload"])
                self.assertEqual(captured["payload"]["model"], model)

    def test_non_claude_models_include_zero_temperature(self):
        for model in ["gpt-4o-mini", "m1", "llama-3.1-70b", "gemini-2.0-flash"]:
            with self.subTest(model=model):
                captured = {}

                def transport(payload, captured=captured):
                    captured["payload"] = payload
                    return {
                        "answers": {
                            "addressed_to_agent": {"probability": 0.5},
                        }
                    }

                decider = OpenAICompatibleDecider(
                    "key", model=model, transport=transport
                )
                run(decider.decide([addressed_to_agent()]))
                self.assertEqual(captured["payload"]["temperature"], 0)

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

    def test_openai_compatible_empty_model_suffix_raises(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            for spec in ("openai-compatible:", "openai-compatible:   ",
                         "  openai-compatible:  ", "OpenAI-Compatible:"):
                with self.subTest(spec=spec):
                    with self.assertRaises(ValueError) as ctx:
                        resolve_decider(spec)
                    self.assertIn("decider model after ':' must not be empty",
                                  str(ctx.exception))

    def test_openai_compatible_defaults(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            d = resolve_decider("openai-compatible")
            self.assertEqual(d.base_url, "https://api.openai.com/v1")
            self.assertEqual(d.model, "gpt-4o-mini")

    def test_openai_compatible_missing_key_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                resolve_decider("openai-compatible")

    def test_ollaya_resolves_default_and_model_tags(self):
        from openskydive.decide import OllayaDecider as ExportedOllayaDecider
        from openskydive.ollaya import OllayaDecider

        self.assertIs(ExportedOllayaDecider, OllayaDecider)
        with mock.patch.dict(os.environ, {}, clear=True):
            d = resolve_decider("ollaya")
            self.assertIsInstance(d, OllayaDecider)
            self.assertEqual(d.model, "laya:multilingual")
            self.assertEqual(d.backend, "ollaya:laya:multilingual")
            self.assertEqual(d.base_url, "http://127.0.0.1:11435")
            self.assertEqual(d.timeout, 3.0)
            self.assertEqual(d.api_key, "")

            d = resolve_decider("ollaya:laya:multilingual")
            self.assertIsInstance(d, OllayaDecider)
            self.assertEqual(d.model, "laya:multilingual")

            d = resolve_decider("ollaya:decima:small")
            self.assertEqual(d.model, "decima:small")
            self.assertEqual(d.backend, "ollaya:decima:small")

            d = resolve_decider("  ollaya:laya:multilingual  ")
            self.assertEqual(d.model, "laya:multilingual")

        env = {
            "OPENSKYDIVE_OLLAYA_MODEL": "decima:small",
            "OPENSKYDIVE_OLLAYA_URL": "http://127.0.0.1:9999",
            "OPENSKYDIVE_OLLAYA_TIMEOUT": "2.5",
            "OLLAYA_API_KEY": "ollaya-key",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            d = resolve_decider("ollaya")
            self.assertEqual(d.model, "decima:small")
            self.assertEqual(d.base_url, "http://127.0.0.1:9999")
            self.assertEqual(d.timeout, 2.5)
            self.assertEqual(d.api_key, "ollaya-key")

            d = resolve_decider("ollaya:laya:multilingual")
            self.assertEqual(d.model, "laya:multilingual")

    def test_ollaya_invalid_model_suffixes_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            for spec in ("ollaya:", "ollaya:   ", "  Ollaya:  "):
                with self.subTest(spec=spec):
                    with self.assertRaises(ValueError) as ctx:
                        resolve_decider(spec)
                    self.assertIn(
                        "decider model after ':' must not be empty",
                        str(ctx.exception),
                    )
            for spec in (
                "ollaya: laya:multilingual",
                "ollaya:laya multilingual",
                "ollaya:decima: small",
            ):
                with self.subTest(spec=spec):
                    with self.assertRaises(ValueError) as ctx:
                        resolve_decider(spec)
                    self.assertIn(
                        "decider model must not contain whitespace",
                        str(ctx.exception),
                    )


class _GateFake:
    name = "gate-fake"

    def __init__(self, addressed=0.9, intent=0.9, *, drop=None,
                 duplicate=None, raw=None, fail=None):
        self.addressed = addressed
        self.intent = intent
        self.drop = drop
        self.duplicate = duplicate
        self.raw = raw
        self.fail = fail
        self.calls = []

    async def decide(self, questions, *, text="", images=(), state=None):
        self.calls.append(([q.name for q in questions], text, state))
        if self.fail is not None:
            raise self.fail
        if self.raw is not None:
            return self.raw
        out = []
        for q in questions:
            if q.name == self.drop:
                continue
            probability = (self.addressed if q.name == "addressed_to_agent"
                           else self.intent)
            out.append(Answer(q.name, q.kind, probability=probability))
        if self.duplicate:
            original = next(a for a in out if a.name == self.duplicate)
            out.append(Answer(original.name, original.kind,
                              probability=original.probability))
        return out


class TestVoiceGate(unittest.TestCase):
    def test_question_wording_and_trailing_partial_helper(self):
        from openskydive.decide import is_trailing_partial
        self.assertEqual(
            addressed_to_agent().instructions,
            "`text` is a request or instruction for the computer assistant.")
        self.assertEqual(intent_complete().instructions,
                         "`text` contains a complete request.")
        for text in ("open the", "click the save button and", "open",
                     "click,", "scroll down or"):
            with self.subTest(text=text):
                self.assertTrue(is_trailing_partial(text))
        for text in ("open editor", "click the save button",
                     "Open the editor."):
            with self.subTest(text=text):
                self.assertFalse(is_trailing_partial(text))

    def test_no_decider_and_empty_text_allow(self):
        from openskydive.decide import voice_gate
        self.assertTrue(run(voice_gate(None, "open editor")).verdict)
        d = _GateFake()
        r = run(voice_gate(d, ""))
        self.assertTrue(r.verdict)
        self.assertEqual(d.calls, [])

    def test_valid_pass_block_and_cache(self):
        from openskydive.decide import voice_gate
        d = _GateFake()
        cache = {}
        r = run(voice_gate(d, "open editor", cache=cache))
        self.assertTrue(r.verdict)
        self.assertEqual(r.probs,
                         {"addressed_to_agent": 0.9, "intent_complete": 0.9})
        self.assertFalse(r.cached)
        self.assertIsNone(r.error)
        self.assertEqual(cache, {"open editor": True})
        r2 = run(voice_gate(d, "open editor", cache=cache))
        self.assertTrue(r2.verdict)
        self.assertTrue(r2.cached)
        self.assertEqual(len(d.calls), 1)
        r3 = run(voice_gate(_GateFake(addressed=0.4), "open editor"))
        self.assertFalse(r3.verdict)
        self.assertIn("not addressed", r3.reason)
        r4 = run(voice_gate(_GateFake(intent=0.4), "open editor"))
        self.assertFalse(r4.verdict)
        self.assertEqual(r4.reason, "intent incomplete")
        r5 = run(voice_gate(_GateFake(addressed=0.5, intent=0.5),
                            "open editor"))
        self.assertTrue(r5.verdict)

    def test_trailing_veto_blocks_high_model_score(self):
        from openskydive.decide import voice_gate
        d = _GateFake(addressed=0.98, intent=0.98)
        for text in ("open the", "click the save button and",
                     "click the", "open"):
            with self.subTest(text=text):
                r = run(voice_gate(d, text))
                self.assertFalse(r.verdict)
                self.assertIn("trailing", r.reason)

    def test_malformed_and_exception_fail_open_redacted_not_cached(self):
        from openskydive.decide import voice_gate
        cases = [
            ("missing", dict(drop="intent_complete")),
            ("duplicate", dict(duplicate="addressed_to_agent")),
            ("raw_string", dict(raw="not iterable answers")),
            ("raw_none", dict(raw=None)),
            ("bad_bool", dict(raw=[
                Answer("addressed_to_agent", "predicate", probability=True),
                Answer("intent_complete", "predicate", probability=0.9),
            ])),
            ("out_of_range", dict(raw=[
                Answer("addressed_to_agent", "predicate", probability=1.1),
                Answer("intent_complete", "predicate", probability=0.9),
            ])),
        ]
        for label, kwargs in cases:
            if label == "raw_none":
                d = _GateFake()
                d.raw = None
                # Simulate decider returning literal None rather than a list.
                async def decide_none(questions, **kw):
                    d.calls.append(([], "", None))
                    return None
                d.decide = decide_none
            else:
                d = _GateFake(**kwargs)
            with self.subTest(case=label):
                cache = {}
                r = run(voice_gate(d, "open editor", cache=cache))
                self.assertTrue(r.verdict)
                self.assertIsNotNone(r.error)
                self.assertFalse(r.cached)
                self.assertEqual(cache, {})
        secret = "sk-supersecretvalue123456"
        d = _GateFake(fail=RuntimeError(
            f"down Authorization: Bearer {secret}"))
        cache = {}
        r = run(voice_gate(d, "open editor", cache=cache))
        self.assertTrue(r.verdict)
        self.assertIn("RuntimeError", r.error)
        self.assertNotIn(secret, r.error)
        self.assertIn("[redacted]", r.error)
        self.assertEqual(cache, {})

    def test_incomplete_partials_fail_closed_on_decider_errors(self):
        from openskydive.decide import voice_gate
        secret = "sk-supersecretvalue123456"
        for text in ("I want you to", "can you", "open", "please"):
            with self.subTest(text=text, case="exception"):
                d = _GateFake(fail=RuntimeError(
                    f"HTTPError 500 Authorization: Bearer {secret}"))
                cache = {}
                r = run(voice_gate(d, text, cache=cache))
                self.assertFalse(r.verdict)
                self.assertIn("fail-closed", r.reason)
                self.assertIn("incomplete voice request", r.reason)
                self.assertIsNotNone(r.error)
                self.assertNotIn(secret, r.error)
                self.assertNotIn(secret, r.reason)
                self.assertIn("[redacted]", r.error)
                self.assertFalse(r.cached)
                self.assertEqual(cache, {})

            malformed_cases = (
                ("missing", dict(drop="intent_complete")),
                ("duplicate", dict(duplicate="addressed_to_agent")),
                ("out_of_range", dict(raw=[
                    Answer("addressed_to_agent", "predicate",
                           probability=1.1),
                    Answer("intent_complete", "predicate", probability=0.9),
                ])),
            )
            for label, kwargs in malformed_cases:
                with self.subTest(text=text, case=label):
                    d = _GateFake(**kwargs)
                    cache = {}
                    r = run(voice_gate(d, text, cache=cache))
                    self.assertFalse(r.verdict)
                    self.assertIn("fail-closed", r.reason)
                    self.assertIsNotNone(r.error)
                    self.assertFalse(r.cached)
                    self.assertEqual(cache, {})

    def test_actionable_request_still_fails_open_on_decider_errors(self):
        from openskydive.decide import voice_gate
        secret = "sk-supersecretvalue123456"
        d = _GateFake(fail=RuntimeError(
            f"HTTPError 500 Authorization: Bearer {secret}"))
        cache = {}
        r = run(voice_gate(d, "open editor", cache=cache))
        self.assertTrue(r.verdict)
        self.assertIn("fail-open", r.reason)
        self.assertNotIn(secret, r.error)
        self.assertEqual(cache, {})
        bad = _GateFake(raw=[
            Answer("addressed_to_agent", "predicate", probability=1.1),
            Answer("intent_complete", "predicate", probability=0.9),
        ])
        self.assertTrue(run(voice_gate(bad, "open editor")).verdict)

    def test_sync_loop_fallback_applies_incomplete_check(self):
        from openskydive.decide import voice_gate_sync
        secret = "sk-supersecretvalue123456"

        async def call_sync(text):
            with mock.patch(
                "openskydive.decide.asyncio.run",
                side_effect=RuntimeError(
                    f"event loop failure Authorization: Bearer {secret}"),
            ):
                return voice_gate_sync(_GateFake(), text)

        blocked = run(call_sync("I want you to"))
        self.assertFalse(blocked.verdict)
        self.assertIn("fail-closed", blocked.reason)
        self.assertIn("incomplete voice request", blocked.reason)
        self.assertNotIn(secret, blocked.error)
        self.assertNotIn(secret, blocked.reason)
        self.assertIn("[redacted]", blocked.error)
        allowed = run(call_sync("open editor"))
        self.assertTrue(allowed.verdict)
        self.assertIn("fail-open", allowed.reason)
        self.assertNotIn(secret, allowed.error)
        self.assertIn("[redacted]", allowed.error)

    def test_per_decider_threshold_and_sync_wrapper(self):
        from openskydive.decide import VoiceGateResult, voice_gate_sync

        class ThresholdDecider(_GateFake):
            addressed_threshold = 0.60

        d = ThresholdDecider(addressed=0.55, intent=0.9)
        r = voice_gate_sync(d, "open editor")
        self.assertIsInstance(r, VoiceGateResult)
        self.assertFalse(r.verdict)
        self.assertTrue(voice_gate_sync(
            ThresholdDecider(addressed=0.60, intent=0.60),
            "open editor").verdict)
        # Generic default stays 0.50.
        self.assertTrue(voice_gate_sync(
            _GateFake(addressed=0.55, intent=0.55), "open editor").verdict)

    def test_generator_and_dict_answers_accepted(self):
        from openskydive.decide import voice_gate

        class GenDecider(_GateFake):
            async def decide(self, questions, **kw):
                return (
                    Answer("addressed_to_agent", "predicate",
                           probability=0.8),
                    Answer("intent_complete", "predicate", probability=0.8),
                )

        self.assertTrue(run(voice_gate(GenDecider(), "open editor")).verdict)

        class DictDecider(_GateFake):
            async def decide(self, questions, **kw):
                return [
                    {"name": "addressed_to_agent", "probability": 0.8},
                    {"name": "intent_complete", "probability": 0.8},
                ]

        self.assertTrue(run(voice_gate(DictDecider(), "open editor")).verdict)


    def test_decider_prompt_handles_noisy_transcripts(self):
        from openskydive.decide import _SYSTEM_PROMPT
        low = _SYSTEM_PROMPT.lower()
        self.assertIn("speech-to-text", low)
        self.assertIn("typos", low)
        self.assertIn("intends by meaning", low)
        self.assertIn("do not reject a clear actionable request", low)


if __name__ == "__main__":
    unittest.main()
