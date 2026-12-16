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

    def test_make_root_frame_parent_embeds_in_frame(self):
        # Specific-host embedding: a Frame parent gets a child Frame
        # (panel widgets inside the host's own layout), not a Toplevel.
        from openskydive.gui import _make_root

        class Frame:
            def __init__(self, parent, width=None, height=None):
                self.parent = parent
                self.size = (width, height)

        class FakeTk:
            def Toplevel(self, parent):
                return ("toplevel", parent)

            def Tk(self):
                return "own-root"

        FakeTk.Frame = Frame

        host_frame = Frame(object())
        made = _make_root(FakeTk(), host_frame)
        self.assertIsInstance(made, Frame)
        self.assertIs(made.parent, host_frame)
        self.assertEqual(made.size, (540, 248))


class TestRunGuiHosting(unittest.TestCase):
    def test_run_gui_hosted_returns_window_without_mainloop(self):
        # In-app hosting: with a parent, run_gui builds the panel as a
        # Toplevel and returns it — the host mainloop drives it.
        from unittest.mock import MagicMock, patch
        import openskydive.gui as gui_mod

        fake_win = MagicMock()
        session = StubSession()
        parent = object()
        with patch.object(gui_mod, "ControlWindow",
                          return_value=fake_win) as cls:
            out = gui_mod.run_gui(session, parent=parent)
        self.assertIs(out, fake_win)
        self.assertEqual(cls.call_args.kwargs.get("parent"), parent)
        fake_win.mainloop.assert_not_called()

    def test_run_gui_standalone_runs_mainloop(self):
        from unittest.mock import MagicMock, patch
        import openskydive.gui as gui_mod

        fake_win = MagicMock()
        with patch.object(gui_mod, "ControlWindow", return_value=fake_win):
            out = gui_mod.run_gui(StubSession())
        self.assertIs(out, fake_win)
        fake_win.mainloop.assert_called_once_with()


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
