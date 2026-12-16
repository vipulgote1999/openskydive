import unittest

from openskydive.gui import GuiController, parse_speed


class StubSession:
    def __init__(self):
        self.ran = []
        self.stopped = 0
        self.speeds = []

    def run_instruction(self, text, input_mode="text"):
        self.ran.append((text, input_mode))
        return text

    def stop(self):
        self.stopped += 1

    def set_cursor_speed(self, speed):
        self.speeds.append(speed)


class TestMakeRoot(unittest.TestCase):
    def test_make_root_selects_toplevel_when_hosted(self):
        # In-app hosting design: with a host parent, the control
        # window is a Toplevel inside the host's Tk root (host owns
        # the mainloop); without one it creates its own Tk root.
        from openskydive.gui import _make_root

        class FakeTk:
            def Tk(self):
                return "own-root"

            def Toplevel(self, parent):
                return ("toplevel", parent)

        sentinel = object()
        self.assertEqual(_make_root(FakeTk(), sentinel), ("toplevel", sentinel))
        self.assertEqual(_make_root(FakeTk(), None), "own-root")


class TestParseSpeed(unittest.TestCase):
    def test_parse_speed_clamps_to_session_range(self):
        self.assertEqual(parse_speed("2"), 2.0)
        self.assertEqual(parse_speed("0.01"), 0.1)   # clamped low
        self.assertEqual(parse_speed("99"), 10.0)    # clamped high
        self.assertEqual(parse_speed(" 0.5 "), 0.5)

    def test_parse_speed_rejects_garbage(self):
        for bad in ("", "fast", None):
            with self.assertRaises(ValueError):
                parse_speed(bad)


class TestGuiController(unittest.TestCase):
    def test_submit_runs_instruction_and_clears_running(self):
        session = StubSession()
        ctl = GuiController(session)
        self.assertTrue(ctl.submit(" click at 42,77 "))
        self.assertTrue(ctl.running)
        ctl.pump()  # executes the pending run (test seam for the worker)
        self.assertFalse(ctl.running)
        self.assertEqual(session.ran, [("click at 42,77", "text")])
        self.assertEqual(ctl.last_result, "click at 42,77")

    def test_submit_rejects_empty_and_double_submit(self):
        session = StubSession()
        ctl = GuiController(session)
        self.assertFalse(ctl.submit("   "))
        self.assertTrue(ctl.submit("open editor"))
        self.assertFalse(ctl.submit("click again"))  # already running
        ctl.pump()
        self.assertEqual(session.ran, [("open editor", "text")])

    def test_stop_and_speed_delegate_to_session(self):
        session = StubSession()
        ctl = GuiController(session)
        ctl.stop()
        ctl.set_speed("3.5")
        self.assertEqual(session.stopped, 1)
        self.assertEqual(session.speeds, [3.5])
        with self.assertRaises(ValueError):
            ctl.set_speed("turbo")
        self.assertEqual(session.speeds, [3.5])  # unchanged on bad input


if __name__ == "__main__":
    unittest.main()
