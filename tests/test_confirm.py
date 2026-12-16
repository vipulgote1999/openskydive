import re
import unittest
from dataclasses import FrozenInstanceError

from openskydive.actions import Action
from openskydive.safety import (
    ActionBlocked, ConfirmationDecision, ConfirmationRequest, Decision,
    SafetyGuard, allowing_confirmer, denying_confirmer,
    interactive_confirmer,
)


def _delete_action(target="notes.txt"):
    return Action("delete_file", {"target": target})


class TestConfirmationDataclasses(unittest.TestCase):
    def test_confirmation_request_defaults_and_frozen(self):
        req = ConfirmationRequest(confirm_id="c1", action="delete x")
        self.assertEqual(req.confirm_id, "c1")
        self.assertEqual(req.action, "delete x")
        self.assertEqual(req.description, "delete x")
        self.assertEqual(req.kind, "")
        self.assertEqual(req.reason, "")
        self.assertEqual(req.source, "")
        self.assertIsNone(req.timeout_s)
        self.assertEqual(req.summary, "")
        with self.assertRaises(FrozenInstanceError):
            req.action = "other"

    def test_confirmation_request_full_fields(self):
        req = ConfirmationRequest(
            "confirm-abc", "send_message text='hi'", "send_message",
            "irreversible", "webui", 12.5, "send a message")
        self.assertEqual(req.kind, "send_message")
        self.assertEqual(req.reason, "irreversible")
        self.assertEqual(req.source, "webui")
        self.assertEqual(req.timeout_s, 12.5)
        self.assertEqual(req.summary, "send a message")

    def test_confirmation_decision_defaults_truthiness_and_frozen(self):
        allowed = ConfirmationDecision(approved=True)
        self.assertTrue(allowed)
        self.assertTrue(bool(allowed))
        self.assertEqual(allowed.reason, "")
        self.assertEqual(allowed.source, "")
        self.assertFalse(allowed.timed_out)
        self.assertEqual(allowed.confirm_id, "")
        denied = ConfirmationDecision(approved=False, reason="no",
                                      source="test", timed_out=True,
                                      confirm_id="cid")
        self.assertFalse(denied)
        self.assertEqual(denied.reason, "no")
        self.assertEqual(denied.source, "test")
        self.assertTrue(denied.timed_out)
        self.assertEqual(denied.confirm_id, "cid")
        with self.assertRaises(FrozenInstanceError):
            denied.approved = True


class TestConfirmationCallableAdapters(unittest.TestCase):
    def test_one_arg_action_confirmer_compatibility(self):
        seen = []

        def confirmer(action):
            seen.append(action)
            return True

        SafetyGuard(confirmer).authorize(_delete_action())
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], Action)
        self.assertEqual(seen[0].kind, "delete_file")

    def test_two_arg_action_decision_confirmer_compatibility(self):
        seen = []

        def confirmer(action, decision):
            seen.append((action, decision))
            return decision.verdict == "risky"

        SafetyGuard(confirmer).authorize(_delete_action())
        self.assertEqual(len(seen), 1)
        action, decision = seen[0]
        self.assertIsInstance(action, Action)
        self.assertIsInstance(decision, Decision)
        self.assertEqual(decision.verdict, "risky")
        self.assertIn("irreversible", decision.reason)

        def deny(action, decision):
            return False

        with self.assertRaises(PermissionError):
            SafetyGuard(deny).authorize(_delete_action())

    def test_structured_confirmer_by_name_receives_request(self):
        seen = []

        def confirmer(request):
            seen.append(request)
            return ConfirmationDecision(
                approved=True, reason="ok", source="unit",
                confirm_id=request.confirm_id)

        action = _delete_action()
        SafetyGuard(confirmer).authorize(action)
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertIsInstance(req, ConfirmationRequest)
        self.assertTrue(req.confirm_id.startswith("confirm-"))
        self.assertRegex(req.confirm_id, r"^[A-Za-z0-9_-]+$")
        self.assertEqual(req.action, action.describe())
        self.assertEqual(req.kind, "delete_file")
        self.assertIn("irreversible", req.reason)
        self.assertEqual(req.source, "safety")
        self.assertIsNone(req.timeout_s)

    def test_structured_confirmer_by_annotation_receives_request(self):
        seen = []

        def confirmer(payload: ConfirmationRequest):
            seen.append(payload)
            return True

        SafetyGuard(confirmer).authorize(_delete_action())
        self.assertIsInstance(seen[0], ConfirmationRequest)

    def test_structured_decision_reason_source_and_id_propagate(self):
        seen = []

        def confirmer(request):
            seen.append(request)
            return ConfirmationDecision(
                approved=False, reason="operator denied",
                source="unit-console", confirm_id=request.confirm_id)

        with self.assertRaises(PermissionError) as cm:
            SafetyGuard(confirmer).authorize(_delete_action())
        text = str(cm.exception)
        self.assertIn("risky action not confirmed", text)
        self.assertIn("operator denied", text)
        self.assertIn("source=unit-console", text)

    def test_structured_confirm_ids_are_unique(self):
        ids = []

        def confirmer(request):
            ids.append(request.confirm_id)
            return ConfirmationDecision(approved=True)

        guard = SafetyGuard(confirmer)
        guard.authorize(_delete_action("a"))
        guard.authorize(_delete_action("b"))
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        for cid in ids:
            self.assertFalse(re.fullmatch(r"confirm-\d+", cid))
            self.assertRegex(cid, r"^confirm-[A-Za-z0-9_-]{8,}$")

    def test_structured_decision_timed_out_and_approved_still_denies(self):
        def confirmer(request):
            return ConfirmationDecision(
                approved=True, timed_out=True, confirm_id=request.confirm_id)

        with self.assertRaises(PermissionError) as cm:
            SafetyGuard(confirmer).authorize(_delete_action())
        text = str(cm.exception)
        self.assertIn("approval timed out", text)
        self.assertIn("source=confirmer", text)

    def test_confirmer_exception_fails_closed_without_leaking_message(self):
        def confirmer(request):
            raise RuntimeError("secret-token-value")

        with self.assertRaises(PermissionError) as cm:
            SafetyGuard(confirmer).authorize(_delete_action())
        text = str(cm.exception)
        self.assertIn("risky action not confirmed", text)
        self.assertIn("confirmation failed: RuntimeError", text)
        self.assertNotIn("secret-token-value", text)

    def test_blocked_action_never_invokes_confirmer(self):
        calls = []

        def confirmer(request):
            calls.append(request)
            return True

        with self.assertRaises(ActionBlocked):
            SafetyGuard(confirmer).authorize(
                Action("type", {"text": "rm -rf / "}))
        self.assertEqual(calls, [])


class TestInteractiveConfirmer(unittest.TestCase):
    def test_explicit_yes_only(self):
        for answer in ("y", "Y\n", " yes ", "YES"):
            decision = interactive_confirmer(lambda prompt, a=answer: a)(
                _delete_action())
            self.assertTrue(decision)
            self.assertTrue(decision.approved)
            self.assertEqual(decision.source, "interactive")
        for answer in ("", "n", "no", "maybe", "true", "1", None, 1):
            decision = interactive_confirmer(lambda prompt, a=answer: a)(
                _delete_action())
            self.assertFalse(decision)
            self.assertEqual(decision.approved, False)
            self.assertEqual(decision.source, "interactive")

    def test_eof_oserror_keyboardinterrupt_and_exception_deny_with_reason(self):
        cases = [
            (EOFError(), "EOF"),
            (OSError("api_key=leakme"), "unavailable"),
            (KeyboardInterrupt(), "interrupted"),
            (RuntimeError("password=leakme"), "failed"),
        ]
        for exc, expected in cases:
            def raise_it(prompt, exc=exc):
                raise exc

            decision = interactive_confirmer(raise_it)(_delete_action())
            self.assertFalse(decision)
            self.assertFalse(decision.approved)
            self.assertFalse(decision.timed_out)
            self.assertEqual(decision.source, "interactive")
            self.assertIn(expected, decision.reason)
            self.assertNotIn("leakme", decision.reason)

    def test_structured_request_reason_and_id_used(self):
        prompts = []

        def ask(prompt):
            prompts.append(prompt)
            return "y"

        req = ConfirmationRequest(
            confirm_id="confirm-test", action="send_message text='hi'",
            kind="send_message", reason="sends external data",
            source="unit", timeout_s=3.0)
        decision = interactive_confirmer(ask)(req)
        self.assertTrue(decision)
        self.assertEqual(decision.confirm_id, "confirm-test")
        self.assertEqual(decision.source, "interactive")
        self.assertIn("send_message text='hi'", prompts[0])
        self.assertIn("sends external data", prompts[0])

    def test_interactive_through_guard(self):
        prompts = []
        guard = SafetyGuard(interactive_confirmer(
            lambda prompt: (prompts.append(prompt), "y\n")[1]))
        guard.authorize(_delete_action())
        self.assertIn("delete_file", prompts[0])
        self.assertIn("irreversible", prompts[0])

        denying = SafetyGuard(interactive_confirmer(lambda prompt: "n\n"))
        with self.assertRaises(PermissionError) as cm:
            denying.authorize(_delete_action())
        self.assertIn("denied by user", str(cm.exception))
        self.assertIn("source=interactive", str(cm.exception))


class TestDefaultDeny(unittest.TestCase):
    def test_no_confirmer_default_deny(self):
        with self.assertRaises(PermissionError) as cm:
            SafetyGuard().authorize(_delete_action())
        text = str(cm.exception)
        self.assertIn("risky action not confirmed", text)
        self.assertIn("default deny", text)
        self.assertIn("source=default-deny", text)

    def test_denying_confirmer_source(self):
        action = _delete_action()
        decision = denying_confirmer(action)
        self.assertIsInstance(decision, ConfirmationDecision)
        self.assertFalse(decision)
        self.assertEqual(decision.source, "default-deny")
        self.assertEqual(decision.approved, False)
        with self.assertRaises(PermissionError) as cm:
            SafetyGuard(denying_confirmer).authorize(action)
        self.assertIn("source=default-deny", str(cm.exception))

    def test_allowing_confirmer_source(self):
        action = _delete_action()
        decision = allowing_confirmer(action)
        self.assertIsInstance(decision, ConfirmationDecision)
        self.assertTrue(decision)
        self.assertEqual(decision.source, "auto-confirm")
        SafetyGuard(allowing_confirmer).authorize(action)


if __name__ == "__main__":
    unittest.main()
