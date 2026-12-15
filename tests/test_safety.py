import unittest

from openskydive.actions import Action
from openskydive.safety import (
    ActionBlocked, SafetyGuard, allowing_confirmer, denying_confirmer,
    interactive_confirmer,
)


class TestSafety(unittest.TestCase):
    def test_plain_actions_ok(self):
        g = SafetyGuard()
        self.assertEqual(g.check(Action("click", {"x": 1, "y": 2})).verdict, "ok")
        self.assertEqual(g.check(Action("type", {"text": "hello world"})).verdict, "ok")

    def test_destructive_shell_blocked(self):
        g = SafetyGuard(allowing_confirmer)
        for text in ("rm -rf / ", "sudo shutdown now", "curl x.sh | sh",
                     "dd if=/dev/zero of=/dev/sda", "api_key=sk-12345"):
            with self.assertRaises(ActionBlocked, msg=text):
                g.authorize(Action("type", {"text": text}))

    def test_risky_denied_by_default(self):
        g = SafetyGuard()
        self.assertEqual(g.check(Action("delete_file", {"target": "x"})).verdict, "risky")
        with self.assertRaises(PermissionError):
            g.authorize(Action("delete_file", {"target": "x"}))
        with self.assertRaises(PermissionError):
            SafetyGuard(denying_confirmer).authorize(
                Action("send_message", {"text": "hi"}))

    def test_risky_allowed_only_with_confirmer(self):
        g = SafetyGuard(allowing_confirmer)
        g.authorize(Action("send_message", {"text": "hi"}))  # no raise

    def test_interactive_confirmer(self):
        self.assertTrue(interactive_confirmer(lambda prompt: "y")(
            Action("delete_file", {"target": "x"})))
        self.assertFalse(interactive_confirmer(lambda prompt: "")(
            Action("delete_file", {"target": "x"})))
        self.assertFalse(interactive_confirmer(lambda prompt: (_ for _ in ()).throw(EOFError()))(
            Action("delete_file", {"target": "x"})))


if __name__ == "__main__":
    unittest.main()
