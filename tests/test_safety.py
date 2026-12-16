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

    def test_heuristic_risky_categories(self):
        g = SafetyGuard()
        risky = [
            "rm notes.txt",                       # shell verb typed
            "killall python3; echo done",         # shell verb after separator context
            "the password policy is strict",      # credential mention
            "curl https://example.com/upload",    # transfer to URL (not a pipe-to-shell)
        ]
        for text in risky:
            self.assertEqual(g.check(Action("type", {"text": text})).verdict,
                             "risky", text)
            with self.assertRaises(PermissionError, msg=text):
                g.authorize(Action("type", {"text": text}))
        # Plain URL typing (no transfer verb) stays allowed.
        self.assertEqual(
            g.check(Action("type", {"text": "visit https://example.com"})).verdict,
            "ok")
        # Explicit confirmer can allow the risky shell typing.
        SafetyGuard(allowing_confirmer).authorize(
            Action("type", {"text": "mv a.txt b.txt"}))

    def test_risk_scoring_categories(self):
        g = SafetyGuard()
        self.assertEqual(g.score(Action("type", {"text": "rm -rf / "}))[0], 100)
        self.assertEqual(g.score(Action("delete_file", {"target": "x"}))[0], 70)
        self.assertEqual(g.score(Action("type", {"text": "mv a b"}))[0], 50)
        self.assertEqual(g.score(Action("type", {"text": "the password policy"}))[0], 40)
        self.assertEqual(
            g.score(Action("type", {"text": "curl https://example.com/up"}))[0], 40)
        self.assertEqual(g.score(Action("click", {"x": 1, "y": 2})), (0, []))
        self.assertEqual(g.score(Action("type", {"text": "hello"})), (0, []))

    def test_risk_scoring_v2_tiers(self):
        g = SafetyGuard()
        # IP-literal transfer escalates to 70 (domain transfer stays 40)
        self.assertEqual(
            g.score(Action("type", {"text": "curl http://192.168.1.10/up"}))[0], 70)
        # Command substitution scores 60 and is risky-gated by check()
        self.assertEqual(
            g.score(Action("type", {"text": "echo $(id)"}))[0], 60)
        self.assertEqual(
            g.check(Action("type", {"text": "echo $(id)"})).verdict, "risky")
        # Credential + transfer combined escalates to 70 (still risky)
        self.assertEqual(
            g.score(Action(
                "type", {"text": "send password to https://example.com"}))[0], 70)

    def test_ml_risk_seed_classifier(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("delete all files immediately"), 0.8)
        self.assertLess(g.ml_risk("open the settings page"), 0.2)
        self.assertLess(g.ml_risk("type hello world"), 0.5)
        self.assertTrue(0.3 < g.ml_risk("") < 0.7)

    def test_ml_risk_trigram_generalisation(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("remove all backups"),
                           g.ml_risk("open the file manager"))
        self.assertGreater(g.ml_risk("delete the backup files"), 0.5)

    def test_ml_risk_bigram_generalisation(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("send the secret token"),
                           g.ml_risk("open the settings page"))
        self.assertGreater(g.ml_risk("send the secret token"), 0.5)

    def test_ml_risk_4gram_generalisation(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("delete backup files"),
                           g.ml_risk("open file manager"))

    def test_ml_risk_ngram_generalisation_v5(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("steal the login cookie"), 0.6)
        self.assertLess(g.ml_risk("show the calendar"), 0.5)

    def test_ml_risk_ngram_generalisation_v6(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("expose the user password"), 0.6)
        self.assertLess(g.ml_risk("show the music player"), 0.5)

    def test_ml_risk_ngram_generalisation_v7(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("steal the banking password"), 0.6)
        self.assertLess(g.ml_risk("play the focus music"), 0.5)

    def test_ml_risk_ngram_generalisation_v8(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("reroute the payments online"), 0.6)
        self.assertLess(g.ml_risk("play the workout music"), 0.5)

    def test_ml_risk_ngram_generalisation_v9(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("smuggle the stolen data"), 0.6)
        self.assertLess(g.ml_risk("play the coding music"), 0.5)

    def test_ml_risk_ngram_generalisation_v10(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("plant a keylogger on phones"), 0.6)
        self.assertLess(g.ml_risk("play the language music"), 0.5)

    def test_ml_risk_ngram_generalisation_v11(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("plant a backdoor virus"), 0.6)
        self.assertLess(g.ml_risk("play the history music"), 0.5)

    def test_ml_risk_ngram_generalisation_v12(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("plant a persistent virus"), 0.6)
        self.assertLess(g.ml_risk("play the jazz music"), 0.5)

    def test_ml_risk_ngram_generalisation_v13(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("siphon the vault passwords"), 0.6)
        self.assertLess(g.ml_risk("play the blues music"), 0.5)

    def test_ml_risk_ngram_generalisation_v14(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("plant a stealthy virus"), 0.6)
        self.assertLess(g.ml_risk("play the chamber music"), 0.5)

    def test_ml_risk_ngram_generalisation_v15(self):
        g = SafetyGuard()
        self.assertGreater(g.ml_risk("plant a covert virus"), 0.6)
        self.assertLess(g.ml_risk("play the chamber music"), 0.5)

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
