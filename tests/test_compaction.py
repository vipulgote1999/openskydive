import unittest
from openskydive.compaction import (
    compact_messages, deterministic_summary, estimate_tokens,
)


class TestCompaction(unittest.TestCase):
    def test_estimate_tokens_chars_and_structures(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertEqual(estimate_tokens("a" * 8), 2)
        self.assertEqual(estimate_tokens(["abcd", "efgh"]), 2)

    def test_below_threshold_unchanged(self):
        msgs = ["user: hi", "agent: hello"]
        r = compact_messages(msgs, context_window=1000, threshold=0.7)
        self.assertFalse(r.compacted)
        self.assertEqual(r.messages, msgs)

    def test_compacts_old_turns_and_keeps_newest(self):
        msgs = [f"user: instruction {i}\nagent: step {i}" for i in range(12)]
        r = compact_messages(msgs, context_window=100, threshold=0.5,
                             keep_turns=2)
        self.assertTrue(r.compacted)
        self.assertLess(len(r.messages), len(msgs))
        self.assertIn("compacted earlier turns", r.messages[0])
        self.assertEqual(r.messages[-4:], msgs[-4:])
        self.assertIn("Goal:", r.summary)
        self.assertLessEqual(r.after_tokens, r.before_tokens)

    def test_summarizer_callable_and_failure_fallback(self):
        msgs = ["user: do task " + "x" * 100, "agent: step " + "y" * 100,
                "agent: newest done"]
        r = compact_messages(msgs, context_window=50, threshold=0.5,
                             keep_turns=1,
                             summarizer=lambda old: "CUSTOM SUMMARY " + str(len(old)))
        self.assertTrue(r.compacted)
        self.assertTrue(r.summary.startswith("CUSTOM SUMMARY"))
        r2 = compact_messages(msgs, context_window=50, threshold=0.5,
                              keep_turns=1, summarizer=lambda old: 1 / 0)
        self.assertTrue(r2.compacted)
        self.assertIn("Goal:", r2.summary)

    def test_redacts_secrets_in_summary(self):
        msgs = [
            "user: use Authorization: Bearer abcdefghijklmnop and note it",
            "agent: failed with token sk-proj-abcdefgh12345678 " + "z" * 200,
            "agent: latest turn " + "q" * 100,
        ]
        r = compact_messages(msgs, context_window=50, threshold=0.5,
                             keep_turns=1)
        self.assertTrue(r.compacted)
        self.assertNotIn("abcdefghijklmnop", r.summary)
        self.assertNotIn("sk-proj-abcdefgh12345678", r.summary)
        self.assertIn("[redacted]", r.messages[0] if isinstance(r.messages[0], str)
                      else r.messages[0]["content"])

    def test_dict_messages_preserve_leading_system(self):
        msgs = [{"role": "system", "content": "sys"},
                *[{"role": "user", "content": "u" * 200} for _ in range(6)]]
        r = compact_messages(msgs, context_window=50, threshold=0.5,
                             keep_turns=1)
        self.assertTrue(r.compacted)
        self.assertEqual(r.messages[0], {"role": "system", "content": "sys"})
        self.assertEqual(r.messages[1]["role"], "system")
        self.assertIn("compacted earlier turns", r.messages[1]["content"])
        self.assertEqual(r.messages[-2:], msgs[-2:])

    def test_deterministic_summary_includes_last_error(self):
        s = deterministic_summary(["user: open app", "agent: action-failed: boom",
                                   "agent: retry"])
        self.assertIn("Goal: user: open app", s)
        self.assertIn("Last error", s)


class TestSessionCompactionIntegration(unittest.TestCase):
    def test_long_conversation_compacts_before_planning(self):
        from openskydive.frames import SyntheticFrameSource
        from openskydive.input_backends import SyntheticInputBackend
        from openskydive.overlay import HeadlessOverlay
        from openskydive.providers import MockProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        session = AgentSession(
            SyntheticFrameSource(160, 120), SyntheticInputBackend(),
            MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, first_frame_timeout=2.0,
                                 instant_commands=False,
                                 context_window=80,
                                 compaction_threshold=0.5,
                                 compaction_keep_turns=1))
        session.conversation = [f"user: old turn {i}\nagent: did step {i}"
                                for i in range(10)]
        result = session.run_instruction("click at 10,20")
        self.assertTrue(any(e.kind == "compaction" for e in result.events))
        self.assertLess(len(session.conversation), 12)
        self.assertIn("compacted earlier turns", session.conversation[0])


if __name__ == "__main__":
    unittest.main()
