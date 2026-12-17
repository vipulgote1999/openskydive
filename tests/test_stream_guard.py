import unittest
from openskydive.stream_guard import Delta, MAX_PENDING, StreamGuard


class TestStreamGuard(unittest.TestCase):
    def test_plain_strings_pass_through_including_repeats(self):
        g = StreamGuard()
        self.assertEqual(g.feed("scroll down\n"), "scroll down\n")
        self.assertEqual(g.feed("scroll down\n"), "scroll down\n")
        self.assertIsNone(g.diverged)

    def test_duplicate_chunks_dropped(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("click 10 20", 0, 0)), "click 10 20")
        self.assertEqual(g.feed(Delta("click 10 20", 0, 0)), "")
        self.assertEqual(g.repeats, 1)
        self.assertEqual(g.text, "click 10 20")

    def test_out_of_order_chunks_wait_for_gap(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta(" 20", 8, 0)), "")
        self.assertEqual(g.missing, 1)
        self.assertEqual(g.reordered, 1)
        self.assertEqual(g.feed(Delta("click 10", 0, 0)), "click 10 20")
        self.assertEqual(g.missing, 0)

    def test_overlapping_chunk_reassembled_once(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("click ", 0, 0)), "click ")
        self.assertEqual(g.feed(Delta("click 10", 0, 0)), "10")
        self.assertEqual(g.text, "click 10")

    def test_restart_extends_after_already_run_text(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("click 10", 0, 0)), "click 10")
        self.assertEqual(g.feed(Delta("click 10 20", 0, 1)), " 20")
        self.assertEqual(g.restarts, 1)
        self.assertEqual(g.text, "click 10 20")

    def test_restart_diverging_from_run_text_stops(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("click 10", 0, 0)), "click 10")
        self.assertEqual(g.feed(Delta("type hello", 0, 1)), "")
        self.assertIsNotNone(g.diverged)
        self.assertIn("different lines", g.diverged)
        self.assertEqual(g.feed(Delta("anything", 0, 2)), "")

    def test_same_offset_different_text_diverges(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("click 10", 0, 0)), "click 10")
        self.assertEqual(g.feed(Delta("CLICK 10", 0, 0)), "")
        self.assertIsNotNone(g.diverged)

    def test_negative_offset_and_pending_cap_stop_stream(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("x", -1, 0)), "")
        self.assertIsNotNone(g.diverged)
        g2 = StreamGuard()
        for i in range(MAX_PENDING + 1):
            g2.feed(Delta("x", 100 + i, 0))
        self.assertIsNotNone(g2.diverged)
        self.assertIn("too many chunks out of order", g2.diverged)

    def test_late_chunk_from_old_attempt_dropped(self):
        g = StreamGuard()
        self.assertEqual(g.feed(Delta("a", 0, 1)), "a")
        self.assertEqual(g.feed(Delta("old", 0, 0)), "")
        self.assertEqual(g.repeats, 1)


if __name__ == "__main__":
    unittest.main()
