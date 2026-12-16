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


class TestPollStatusListening(unittest.TestCase):
    def _window(self, *, running, was_running, listening, last_result=None,
                listening_active=False):
        from types import SimpleNamespace

        from openskydive.gui import ControlWindow

        win = ControlWindow.__new__(ControlWindow)
        win._was_running = was_running
        win._was_listening = False
        win.controller = SimpleNamespace(
            running=running, last_result=last_result,
            session=SimpleNamespace(listening_level=listening,
                                    listening_active=listening_active))
        win.root = SimpleNamespace(
            after=lambda ms, fn: setattr(win, "_rescheduled", (ms, fn)))
        win._rescheduled = None
        win._status_kwargs = {}

        def config(**kw):
            win._status_kwargs.update(kw)

        win._status = SimpleNamespace(config=config)
        return win

    def test_listening_shows_amber_when_idle(self):
        win = self._window(running=False, was_running=False, listening=0.5)
        win._poll_status()
        self.assertEqual(win._status_kwargs, {"text": "● Listening…", "fg": "#FBBF24"})
        self.assertIsNotNone(win._rescheduled)

    def test_listening_shows_amber_while_running(self):
        win = self._window(running=True, was_running=True, listening=0.5)
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Listening…")
        self.assertEqual(win._status_kwargs["fg"], "#FBBF24")
        self.assertIsNotNone(win._rescheduled)

    def test_finished_transition_takes_precedence_over_listening(self):
        from types import SimpleNamespace

        win = self._window(running=False, was_running=True, listening=0.5,
                           last_result=SimpleNamespace(executed=["click"]))
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Done (1 executed)")
        self.assertFalse(win._was_running)

    def test_ready_restored_when_listening_clears(self):
        win = self._window(running=False, was_running=False, listening=None)
        win._was_listening = True
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Ready")

    def test_finished_run_keeps_polling_for_later_listening_toggle(self):
        # Live bug: after a run finished, polling stopped, so pressing
        # Ctrl+Space later toggled the session but the panel stayed on
        # "Done". Polling must continue and pick up the toggle.
        from types import SimpleNamespace

        win = self._window(running=False, was_running=True, listening=None,
                           last_result=SimpleNamespace(executed=["click"]))
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Done (1 executed)")
        self.assertIsNotNone(win._rescheduled)
        # Listening later turns on; next poll shows Listening…
        win._was_running = False
        win.controller.session.listening_active = True
        win.controller.session.listening_level = 0.0
        win._rescheduled = None
        win._poll_scheduled = False
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Listening…")
        self.assertEqual(win._status_kwargs["fg"], "#FBBF24")

    def test_finished_run_keeps_listening_when_persistent(self):
        # Persistent listening (session.listening_active) outlives a
        # finished run: the panel stays on Listening… and keeps
        # polling instead of settling on the Done summary.
        from types import SimpleNamespace

        win = self._window(
            running=False, was_running=True, listening=0.0,
            listening_active=True,
            last_result=SimpleNamespace(executed=["click"]))
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Listening…")
        self.assertEqual(win._status_kwargs["fg"], "#FBBF24")
        self.assertFalse(win._was_running)
        self.assertIsNotNone(win._rescheduled)


class TestFooterModelStatus(unittest.TestCase):
    def _win(self, model_text, kind):
        from openskydive.gui import ControlWindow

        win = ControlWindow.__new__(ControlWindow)
        win._footer_base = "planned-hybrid · x11"
        win._footer_kw = {}

        class Footer:
            def config(self, **kw):
                win._footer_kw.update(kw)

        win._footer = Footer()
        return win

    def test_footer_shows_unload_reason_and_colour(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        win = self._win(None, None)
        with patch.object(sl, "model_status",
                          return_value=("model unloaded — idle 60s",
                                        "idle-unloaded")):
            win._update_footer()
        self.assertIn("model unloaded — idle 60s", win._footer_kw["text"])
        self.assertEqual(win._footer_kw["fg"], "#8B98B8")

    def test_footer_shows_low_memory_unload_in_amber(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        win = self._win(None, None)
        with patch.object(sl, "model_status",
                          return_value=("model unloaded — low GPU memory (100 MB free)",
                                        "memory-unloaded")):
            win._update_footer()
        self.assertIn("low GPU memory", win._footer_kw["text"])
        self.assertEqual(win._footer_kw["fg"], "#FBBF24")

    def test_footer_shows_blocked_startup_in_red(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        win = self._win(None, None)
        with patch.object(sl, "model_status",
                          return_value=("model not loaded — low GPU memory (601 MB free)",
                                        "blocked")):
            win._update_footer()
        self.assertIn("not loaded", win._footer_kw["text"])
        self.assertEqual(win._footer_kw["fg"], "#F87171")

    def test_footer_loaded_shows_green(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        win = self._win(None, None)
        with patch.object(sl, "model_status",
                          return_value=("model loaded", "loaded")):
            win._update_footer()
        self.assertIn("model loaded", win._footer_kw["text"])
        self.assertEqual(win._footer_kw["fg"], "#34D399")

    def test_footer_no_manager_leaves_base_unchanged(self):
        from unittest.mock import patch
        import openskydive.server_lifecycle as sl

        win = self._win(None, None)
        with patch.object(sl, "model_status", return_value=(None, "")):
            win._update_footer()
        self.assertEqual(win._footer_kw["text"], "planned-hybrid · x11")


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

    def test_parse_speed_rejects_non_finite_values(self):
        for bad in ("nan", "NaN", "inf", "-inf", "Infinity",
                    float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_speed(bad)


class TestGuiControllerMockBlocked(unittest.TestCase):
    def test_mock_without_allow_is_blocked_before_any_run(self):
        from types import SimpleNamespace
        from openskydive.gui import GuiController, MOCK_BLOCKED_ERROR

        session = StubSession()
        session.provider = SimpleNamespace(name="mock")
        session.allow_mock = False
        ctl = GuiController(session)
        self.assertFalse(ctl.submit("open Chrome and play a video"))
        self.assertFalse(ctl.running)
        self.assertEqual(session.ran, [])
        self.assertEqual(ctl.last_error, MOCK_BLOCKED_ERROR)
        self.assertIn("Open Settings", ctl.last_error)

    def test_explicit_allow_mock_runs_but_summary_is_demo_unverified(self):
        from types import SimpleNamespace
        from openskydive.gui import (
            GuiController, _result_summary, result_completion_failed,
        )

        from openskydive.session import SessionResult
        session = StubSession()
        session.provider = SimpleNamespace(name="mock")
        session.allow_mock = True
        session.run_instruction = lambda text, input_mode="text": SessionResult(
            instruction=text, input_mode=input_mode, executed=["click x=10 y=20"])
        ctl = GuiController(session)
        self.assertTrue(ctl.submit("click at 10,20"))
        ctl.pump()
        self.assertEqual(ctl.last_result.executed, ["click x=10 y=20"])
        summary = _result_summary(ctl.last_result, demo_mock=True)
        self.assertIn("Demo/mock planner — not verified", summary)
        self.assertNotIn("Done", summary)
        self.assertIn("Simulated", summary)
        # Failed action with zero executed is not Done either.
        blocked = SimpleNamespace(
            executed=[], denied=[], blocked=["open_app chrome"],
            would_execute=[], stopped_by=None,
            events=[SimpleNamespace(kind="action-failed", text="boom"),
                    SimpleNamespace(kind="planner-done", text="")])
        self.assertTrue(result_completion_failed(blocked))
        self.assertTrue(
            _result_summary(blocked).startswith("Blocked ("))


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


class StubWidget:
    """FloatingStatusWidget stand-in recording the driven state."""

    def __init__(self):
        self.calls = []
        self.ticks = 0
        self.closed = False
        self.text = ""
        self.busy = False
        self.level = None

    def set_status(self, text, busy=False, level=None):
        self.calls.append((text, busy, level))
        self.text, self.busy, self.level = text, busy, level

    def tick(self):
        self.ticks += 1

    def close(self):
        self.closed = True


class TestMakeFloatingWidget(unittest.TestCase):
    def test_standalone_parent_none_creates_widget(self):
        # Standalone Tk-root mode owns the screen placement: the
        # persistent floating widget is created as a child Toplevel
        # of our own root.
        from unittest.mock import MagicMock, patch
        import openskydive.widget as widget_mod
        from openskydive.gui import _make_floating_widget

        fake_tk = object()
        root = object()
        made = MagicMock(name="widget")
        with patch.object(widget_mod, "FloatingStatusWidget",
                          return_value=made) as cls:
            out = _make_floating_widget(fake_tk, root, None)
        self.assertIs(out, made)
        cls.assert_called_once_with(root, tk=fake_tk)

    def test_embedded_parent_gets_no_widget(self):
        # Embedded mode (host Toplevel OR Frame parent): the host owns
        # placement/mainloop, so NO separate always-on-top toplevel is
        # created — it would escape the host layout and fight for the
        # top-center spot.
        from unittest.mock import patch
        import openskydive.widget as widget_mod
        from openskydive.gui import _make_floating_widget

        class Frame:
            pass

        with patch.object(widget_mod, "FloatingStatusWidget") as cls:
            self.assertIsNone(
                _make_floating_widget(object(), object(), Frame()))
            self.assertIsNone(
                _make_floating_widget(object(), object(), object()))
        cls.assert_not_called()

    def test_widget_creation_failure_degrades_to_none(self):
        from unittest.mock import patch
        import openskydive.widget as widget_mod
        from openskydive.gui import _make_floating_widget

        with patch.object(widget_mod, "FloatingStatusWidget",
                          side_effect=RuntimeError("no display")):
            self.assertIsNone(_make_floating_widget(object(), object(), None))


class TestPollStatusWidgetDrive(unittest.TestCase):
    def _window(self, *, running, was_running, listening, last_result=None,
                listening_active=False):
        from types import SimpleNamespace

        from openskydive.gui import ControlWindow

        win = ControlWindow.__new__(ControlWindow)
        win._was_running = was_running
        win._was_listening = False
        win._status_text = "● Ready"
        win.controller = SimpleNamespace(
            running=running, last_result=last_result,
            session=SimpleNamespace(listening_level=listening,
                                    listening_active=listening_active))
        win.root = SimpleNamespace(
            after=lambda ms, fn: setattr(win, "_rescheduled", (ms, fn)),
            destroy=lambda: setattr(win, "_destroyed", True))
        win._rescheduled = None
        win._destroyed = False
        win._widget = StubWidget()
        win._status_kwargs = {}

        def config(**kw):
            win._status_kwargs.update(kw)

        win._status = SimpleNamespace(config=config)
        return win

    def test_poll_drives_widget_busy_and_level_while_listening(self):
        win = self._window(running=True, was_running=True, listening=0.5)
        win._poll_status()
        self.assertEqual(win._widget.text, "● Listening…")
        self.assertTrue(win._widget.busy)
        self.assertEqual(win._widget.level, 0.5)
        self.assertGreaterEqual(win._widget.ticks, 1)

    def test_poll_drives_widget_idle_ready_when_listening_clears(self):
        win = self._window(running=False, was_running=False, listening=None)
        win._was_listening = True
        win._poll_status()
        self.assertEqual(win._widget.text, "● Ready")
        self.assertFalse(win._widget.busy)
        self.assertIsNone(win._widget.level)

    def test_finished_result_clears_widget_level(self):
        # Finished-summary precedence (panel shows Done, not
        # Listening): the widget must not keep pulsing amber bars
        # from a stale listening_level once the run is done.
        from types import SimpleNamespace

        win = self._window(running=False, was_running=True, listening=0.5,
                           last_result=SimpleNamespace(executed=["click"]))
        win._poll_status()
        self.assertEqual(win._widget.text, "● Done (1 executed)")
        self.assertFalse(win._widget.busy)
        self.assertIsNone(win._widget.level)

    def test_finished_run_keeps_widget_listening_when_persistent(self):
        from types import SimpleNamespace

        win = self._window(running=False, was_running=True, listening=0.0,
                           listening_active=True,
                           last_result=SimpleNamespace(executed=["click"]))
        win._poll_status()
        self.assertEqual(win._widget.text, "● Listening…")
        self.assertEqual(win._widget.level, 0.0)
        self.assertIsNotNone(win._rescheduled)

    def test_poll_without_widget_is_safe(self):
        # __new__-built windows (and embedded mode) have no widget:
        # polling must not crash — this is the harness the existing
        # TestPollStatusListening tests rely on.
        win = self._window(running=True, was_running=True, listening=0.5)
        win._widget = None
        win._poll_status()
        self.assertEqual(win._status_kwargs["text"], "● Listening…")

    def test_close_destroys_widget_before_root(self):
        win = self._window(running=False, was_running=False, listening=None)
        stub = win._widget
        win.close()
        self.assertTrue(stub.closed)
        self.assertTrue(win._destroyed)


class TestTkOverlayWidgetDrive(unittest.TestCase):
    def _overlay(self):
        from types import SimpleNamespace

        from openskydive.overlay import TkOverlay

        ov = TkOverlay.__new__(TkOverlay)
        ov._widget = StubWidget()
        ov._widget_busy_until = 0.0
        ov._last_text = "caption text"
        ov.listening_level = None
        ov.bg, ov.fg = "#111827", "#f9fafb"
        ov._font_size = 13
        ov._screen_w, ov._screen_h = 1920, 1080
        ov._shape_dpy = False
        ov.canvas = SimpleNamespace(
            delete=lambda *a: None,
            create_rectangle=lambda *a, **k: 1,
            create_text=lambda *a, **k: 2)
        ov.root = SimpleNamespace(
            update_idletasks=lambda: None, update=lambda: None,
            destroy=lambda: setattr(ov, "_root_destroyed", True))
        ov._root_destroyed = False
        ov._draw_caption = lambda: None
        ov._update_shape = lambda: None
        return ov

    def test_set_listening_skips_canvas_pill_when_widget_present(self):
        # The floating widget is THE listening indicator now; the
        # old bottom-right canvas pill only draws as fallback when
        # no widget exists (dedup, user-reported duplication).
        ov = self._overlay()
        rects = []
        texts = []
        ov.canvas.create_rectangle = lambda *a, **k: rects.append(1)
        ov.canvas.create_text = lambda *a, **k: texts.append(1)
        ov.set_listening(0.7)
        self.assertEqual(rects, [])   # no canvas pill rectangles
        self.assertEqual(texts, [])   # no canvas pill text
        # Fallback path preserved when widget creation failed.
        ov._widget = None
        ov.set_listening(0.7)
        self.assertEqual(len(rects), 6)  # pill rect + 5 bars
        self.assertEqual(len(texts), 1)  # "Listening"

    def test_set_listening_drives_widget_level_and_text(self):
        ov = self._overlay()
        ov.set_listening(0.7)
        self.assertEqual(ov._widget.level, 0.7)
        self.assertEqual(ov._widget.text, "Listening")
        ov.set_listening(None)
        self.assertIsNone(ov._widget.level)
        self.assertEqual(ov._widget.text, "caption text")

    def test_show_text_drives_widget_with_busy_pulse_window(self):
        import time

        ov = self._overlay()
        before = time.monotonic()
        ov.show_text("hello widget")
        self.assertEqual(ov._widget.text, "hello widget")
        self.assertTrue(ov._widget.busy)
        self.assertGreater(ov._widget_busy_until, before)
        self.assertLessEqual(ov._widget_busy_until, time.monotonic() + 2.01)

    def test_annotate_refreshes_busy_pulse(self):
        import time

        ov = self._overlay()
        ov._widget_busy_until = time.monotonic() - 5  # long expired
        ov.canvas.create_oval = lambda *a, **k: 3
        ov.annotate(100, 60, 30, "here")
        self.assertGreater(ov._widget_busy_until, time.monotonic())
        self.assertTrue(ov._widget.busy)

    def test_close_destroys_widget(self):
        ov = self._overlay()
        stub = ov._widget
        ov.close()
        self.assertTrue(stub.closed)
        self.assertTrue(ov._root_destroyed)

    def test_pump_does_not_expire_widget_while_listening(self):
        import time

        ov = self._overlay()
        ov.set_listening(0.0)
        # Expire the show_text/annotate busy pulse long ago: while a
        # listening level is present, pump must keep the widget on
        # Listening/busy instead of letting the pulse lapse.
        ov._widget_busy_until = time.monotonic() - 10
        ov.pump()
        self.assertEqual(ov._widget.text, "Listening")
        self.assertEqual(ov._widget.level, 0.0)
        self.assertTrue(ov._widget.busy)
        self.assertFalse(ov._widget.closed)

    def test_show_text_while_listening_keeps_widget_listening(self):
        ov = self._overlay()
        ov.set_listening(0.0)
        ov.show_text("caption busy")
        self.assertEqual(ov._widget.text, "Listening")
        self.assertEqual(ov._widget.level, 0.0)
        self.assertTrue(ov._widget.busy)

    def test_clear_annotations_keeps_listening_widget(self):
        ov = self._overlay()
        ov.set_listening(0.0)
        ov.clear_annotations()
        self.assertEqual(ov._widget.text, "Listening")
        self.assertEqual(ov._widget.level, 0.0)
        self.assertFalse(ov._widget.closed)

    def test_set_listening_none_clears_widget_after_expiry(self):
        import time

        ov = self._overlay()
        ov.set_listening(0.5)
        ov.set_listening(None)
        ov._widget_busy_until = time.monotonic() - 10
        ov.pump()
        self.assertIsNone(ov._widget.level)
        self.assertEqual(ov._widget.text, "caption text")
        self.assertFalse(ov._widget.busy)


if __name__ == "__main__":
    unittest.main()
