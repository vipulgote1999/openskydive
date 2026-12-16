"""Tests for openskydive.cursor_overlay — headless, no display required."""
import math
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from openskydive.frames import BackendUnavailable
from openskydive.cursor_overlay import (
    CursorFrame,
    CursorPhase,
    CursorState,
    CursorStateMachine,
    HeadlessCursorOverlay,
    MAX_MESSAGE_LEN,
    STATE_PRECEDENCE,
    SystemCursorOverlay,
    TkCursorOverlay,
    apply_click_through,
    create_cursor_overlay,
    cursor_overlay_available,
    cursor_overlay_status,
    ease_in_out_cubic,
    flight_duration,
    flight_plan,
    flight_pose,
    palette_for,
    resolve_cursor_overlay,
    sanitize_message,
    state_from_session_event,
)


class TestEventMapping(unittest.TestCase):
    def test_all_states_mapped(self):
        cases = [
            ("instruction", "", CursorState.THINKING),
            ("perceived", "", CursorState.THINKING),
            ("steer", "", CursorState.THINKING),
            ("executed", "", CursorState.WORKING),
            ("preparing", "", CursorState.WORKING),
            ("dry-run", "", CursorState.WORKING),
            ("speak", "", CursorState.WORKING),
            ("overlay", "", CursorState.WORKING),
            ("planner-done", "done", CursorState.DONE),
            ("planner-done", "verified", CursorState.DONE),
            ("planner-done", "accepted", CursorState.DONE),
            ("planner-done", "unverified", CursorState.ERROR),
            ("verify", "attempt 1: verified (ok)", CursorState.DONE),
            ("verify", "attempt 1: not verified (no)", CursorState.ERROR),
            ("verify", "", CursorState.THINKING),
            ("verify-error", "boom", CursorState.ERROR),
            ("unverified", "nope", CursorState.ERROR),
            ("action-failed", "fail", CursorState.ERROR),
            ("provider-error", "fail", CursorState.ERROR),
            ("provider-timeout", "t", CursorState.ERROR),
            ("blocked", "bad", CursorState.ERROR),
            ("denied-risky", "no", CursorState.ERROR),
            ("guide-refused", "no", CursorState.ERROR),
            ("deadline", "late", CursorState.ERROR),
            ("repeat-limit", "loop", CursorState.ERROR),
            ("usage-limit", "cap", CursorState.ERROR),
            ("no-frame", "none", CursorState.ERROR),
            ("stopped", "stop requested", CursorState.PAUSED),
            ("takeover", "user", CursorState.PAUSED),
            ("listening", "", CursorState.LISTENING),
            ("idle", "", CursorState.IDLE),
        ]
        for kind, text, expected in cases:
            with self.subTest(kind=kind, text=text):
                self.assertEqual(state_from_session_event(kind, text), expected)

    def test_session_states_mapped(self):
        self.assertEqual(state_from_session_event("idle"), CursorState.IDLE)
        self.assertEqual(state_from_session_event("running"), CursorState.THINKING)
        self.assertEqual(
            state_from_session_event("paused-by-user"), CursorState.PAUSED)
        self.assertEqual(state_from_session_event("stopped"), CursorState.PAUSED)
        self.assertIsNone(state_from_session_event("unknown-event-xyz"))
        self.assertIsNone(state_from_session_event(""))

    def test_palette_and_icons(self):
        self.assertEqual(palette_for(CursorState.IDLE)[0], "#FF6233")
        self.assertEqual(palette_for(CursorState.DONE)[0], "#1FA971")
        self.assertEqual(palette_for(CursorState.ERROR)[0], "#E3365A")
        self.assertEqual(palette_for(CursorState.PAUSED)[0], "#F2A600")
        self.assertIn(CursorState.PAUSED, STATE_PRECEDENCE)


class TestSanitize(unittest.TestCase):
    def test_secret_redacted_and_truncated(self):
        msg = ("Authorization: Bearer sk-abcdef1234567890abcdef "
               + "x" * 120)
        out = sanitize_message(msg)
        self.assertNotIn("sk-abcdef1234567890abcdef", out)
        self.assertLessEqual(len(out), MAX_MESSAGE_LEN)
        self.assertTrue(out.endswith("\u2026"))

    def test_control_chars_and_whitespace(self):
        self.assertEqual(sanitize_message("  a\n\tb\x00c  "), "a b c")
        self.assertEqual(sanitize_message(None), "")
        self.assertEqual(sanitize_message("short"), "short")


class TestFlightMath(unittest.TestCase):
    def test_flight_arcs_up_and_eases(self):
        plan = flight_plan((0.0, 100.0), (200.0, 100.0), at=0.0)
        self.assertEqual(plan["duration"], flight_duration(200.0))
        mid = flight_pose(plan, 0.5)
        self.assertLess(mid[1], 100.0)  # arcs above straight line
        end = flight_pose(plan, 1.0)
        self.assertAlmostEqual(end[0], 200.0, places=5)
        self.assertAlmostEqual(end[1], 100.0, places=5)
        self.assertEqual(ease_in_out_cubic(0.0), 0.0)
        self.assertAlmostEqual(ease_in_out_cubic(0.5), 0.5)
        self.assertAlmostEqual(ease_in_out_cubic(1.0), 1.0)

    def test_duration_clamped(self):
        self.assertEqual(flight_duration(0), 0.22)
        self.assertEqual(flight_duration(1e9), 0.85)


class TestStateMachine(unittest.TestCase):
    def test_notes_and_aliases(self):
        m = CursorStateMachine()
        self.assertEqual(m.state, CursorState.IDLE)
        self.assertEqual(m.on_thinking().state, CursorState.THINKING)
        self.assertEqual(m.on_verifier_thinking().state, CursorState.THINKING)
        self.assertEqual(m.on_error("boom").state, CursorState.ERROR)
        self.assertEqual(m.on_done().state, CursorState.DONE)
        self.assertEqual(m.on_idle().state, CursorState.IDLE)
        self.assertEqual(m.on_listening(True).state, CursorState.LISTENING)
        self.assertEqual(m.on_listening(False).state, CursorState.IDLE)
        self.assertEqual(m.on_pause("user").state, CursorState.PAUSED)
        self.assertEqual(m.frame.message, "user")
        self.assertEqual(m.on_resume().state, CursorState.THINKING)
        self.assertEqual(m.on_action({"kind": "click", "x": 10, "y": 20}).state,
                         CursorState.WORKING)

    def test_listening_overrides_thinking_but_preserves_it(self):
        m = CursorStateMachine()
        m.note_thinking()
        m.set_listening(True, level=0.5)
        self.assertEqual(m.state, CursorState.LISTENING)
        f = m.frame
        self.assertAlmostEqual(f.level, 0.5)
        self.assertGreater(f.ring_scale, 1.0)
        m.set_listening(False)
        self.assertEqual(m.state, CursorState.THINKING)

    def test_error_overrides_listening(self):
        m = CursorStateMachine()
        m.set_listening(True)
        f = m.handle_event("provider-error", "secret boom", now=10.0)
        self.assertEqual(f.state, CursorState.ERROR)
        self.assertIn("boom", f.message)

    def test_working_preserved_under_listening(self):
        m = CursorStateMachine()
        m.note_action("click", {"x": 100, "y": 100})
        m.set_listening(True)
        self.assertEqual(m.state, CursorState.LISTENING)
        m.set_listening(False)
        self.assertEqual(m.state, CursorState.WORKING)

    def test_paused_cleared_by_listening_or_idle(self):
        m = CursorStateMachine()
        m.note_paused()
        self.assertEqual(m.state, CursorState.PAUSED)
        m.set_listening(True)
        self.assertEqual(m.state, CursorState.LISTENING)
        m.note_paused()
        m.note_idle()
        self.assertEqual(m.state, CursorState.IDLE)

    def test_session_state_transitions(self):
        m = CursorStateMachine()
        self.assertEqual(m.on_state("running").state, CursorState.THINKING)
        self.assertEqual(m.on_state("paused-by-user").state,
                         CursorState.PAUSED)
        self.assertEqual(m.on_state("idle").state, CursorState.IDLE)
        self.assertEqual(m.on_state("done").state, CursorState.DONE)
        self.assertEqual(m.on_state("unknown").state, CursorState.DONE)

    def test_auto_timeouts_done_and_error(self):
        m = CursorStateMachine(done_timeout=1.8, error_timeout=2.0)
        self.assertEqual(
            m.handle_event("planner-done", "ok", now=10.0).state,
            CursorState.DONE)
        self.assertEqual(m.tick(11.5).state, CursorState.DONE)
        self.assertEqual(m.tick(11.8).state, CursorState.IDLE)

        self.assertEqual(
            m.handle_event("action-failed", "nope", now=20.0).state,
            CursorState.ERROR)
        self.assertEqual(m.tick(21.9).state, CursorState.ERROR)
        self.assertEqual(m.tick(22.0).state, CursorState.IDLE)
        self.assertEqual(m.frame.message, "")

    def test_error_shake_decays_once(self):
        m = CursorStateMachine(error_shake=0.6, error_timeout=5.0)
        m.handle_event("blocked", "blocked by guard", now=10.0)
        f0 = m.tick(10.0)
        self.assertEqual(f0.state, CursorState.ERROR)
        self.assertEqual(f0.shake, (0.0, 0.0))
        f1 = m.tick(10.05 + 0.01)
        self.assertNotEqual(f1.shake, (0.0, 0.0))
        f2 = m.tick(10.7)
        self.assertEqual(f2.shake, (0.0, 0.0))
        self.assertGreater(f0.phase.ring_scale, 1.0)

    def test_done_ring_and_check(self):
        m = CursorStateMachine(done_timeout=1.8)
        m.handle_event("verify", "attempt 1: verified", now=5.0)
        f = m.tick(5.1)
        self.assertEqual(f.state, CursorState.DONE)
        self.assertEqual(f.icon, "check")
        self.assertGreater(f.ring_scale, 1.0)

    def test_working_flight_and_click_pulse(self):
        m = CursorStateMachine()
        m.set_pointer(10.0, 10.0)
        f = m.handle_event("executed", "", {"kind": "click", "x": 210,
                                            "y": 110}, now=5.0)
        self.assertEqual(f.state, CursorState.WORKING)
        self.assertEqual(f.target, (210.0, 110.0))
        self.assertEqual(f.x, 10.0)
        dur = m._flight["duration"]
        mid = m.tick(5.0 + dur / 2.0)
        self.assertGreater(mid.x, 10.0)
        self.assertLess(mid.x, 210.0)
        self.assertLess(mid.y, 60.0)  # arc lifts above straight midpoint
        self.assertTrue(mid.trail)
        arrived = m.tick(5.0 + dur + 0.01)
        self.assertAlmostEqual(arrived.x, 210.0, places=3)
        self.assertAlmostEqual(arrived.y, 110.0, places=3)
        self.assertGreater(arrived.click_pulse, 0.0)
        done_pulse = m.tick(5.0 + dur + 0.4)
        self.assertEqual(done_pulse.click_pulse, 0.0)

    def test_working_timeout_fallbacks(self):
        m = CursorStateMachine(working_timeout=1.0)
        m.set_pointer(0.0, 0.0)
        m.handle_event("executed", "", {"x": 50, "y": 50}, now=10.0)
        self.assertEqual(m.tick(11.0).state, CursorState.IDLE)

        m2 = CursorStateMachine(working_timeout=1.0)
        m2.set_session_state("running")
        m2.set_pointer(0.0, 0.0)
        m2.handle_event("executed", "", {"x": 50, "y": 50}, now=10.0)
        self.assertEqual(m2.state, CursorState.WORKING)
        self.assertEqual(m2.tick(11.0).state, CursorState.THINKING)

    def test_note_action_extracts_coords_and_clamps_negative(self):
        m = CursorStateMachine()
        m.set_pointer(5.0, 5.0)
        f = m.note_action("move", {"x1": 40, "y1": 60})
        self.assertEqual(f.target, (40.0, 60.0))
        f2 = m.note_action("move", {"x": -10, "y": -3})
        self.assertEqual(f2.target, (0.0, 0.0))

    def test_working_event_coords_from_text(self):
        m = CursorStateMachine()
        m.set_pointer(1.0, 1.0)
        f = m.handle_event("executed", "click x=123 y=77", now=2.0)
        self.assertEqual(f.state, CursorState.WORKING)
        self.assertEqual(f.target, (123.0, 77.0))

    def test_error_message_sanitized(self):
        m = CursorStateMachine()
        long = "Authorization: Bearer tok_abcdef1234567890 " + "z" * 100
        f = m.handle_event("action-failed", long, now=1.0)
        self.assertEqual(f.state, CursorState.ERROR)
        self.assertNotIn("tok_abcdef1234567890", f.message)
        self.assertLessEqual(len(f.message), MAX_MESSAGE_LEN)
        f2 = m.handle_event("blocked", "", now=2.0)
        self.assertEqual(f2.message, "Blocked")

    def test_voice_level_clamped_and_invalid(self):
        m = CursorStateMachine()
        m.set_listening(True)
        f_low = m.set_voice_level(-5)
        self.assertEqual(m.set_voice_level("bogus"), 0.0)
        self.assertEqual(m.set_voice_level(float("nan")), 0.0)
        self.assertEqual(m.set_voice_level(float("inf")), 0.0)
        self.assertAlmostEqual(m.set_voice_level(2.5), 1.0)
        m.set_voice_level(0.2)
        frame_mid = m.tick(100.0)
        m.set_voice_level(0.9)
        frame_high = m.tick(100.0)
        self.assertGreater(frame_high.ring_scale, frame_mid.ring_scale)
        self.assertGreater(frame_high.level, frame_mid.level)

    def test_tick_monotonic_and_transitions(self):
        m = CursorStateMachine()
        base = time.monotonic()
        f1 = m.tick(base)
        f2 = m.tick(base + 0.5)
        self.assertEqual(f1.state, CursorState.IDLE)
        self.assertGreaterEqual(f2.age, 0.4)
        m.tick(base + 1.0)
        m.note_thinking()
        m.tick(base + 1.1)
        self.assertTrue(m.transitions)
        self.assertEqual(m.transitions[-1][2], CursorState.THINKING)

    def test_event_listener_and_thread_safety(self):
        ov = HeadlessCursorOverlay()
        ev = SimpleNamespace(kind="instruction", text="do it", args=None)
        ov.event_listener(ev)
        self.assertEqual(ov.state, CursorState.THINKING)
        ov.event_listener({"kind": "planner-done", "text": "done"})
        self.assertEqual(ov.state, CursorState.DONE)

        errors = []

        def worker():
            try:
                for _ in range(50):
                    ov.handle_event("executed", "", {"x": 10, "y": 20})
                    ov.tick()
                    ov.set_listening(True, level=0.3)
                    ov.set_listening(False)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertGreater(ov.updates, 100)


class TestHeadlessOverlay(unittest.TestCase):
    def test_updates_events_and_lifecycle(self):
        ov = HeadlessCursorOverlay()
        ov.start()
        self.assertTrue(ov.started)
        frame = ov.refresh()
        self.assertEqual(frame.state, CursorState.IDLE)
        ov.on_thinking()
        ov.on_action({"kind": "click", "x": 5, "y": 6})
        ov.on_done()
        self.assertGreaterEqual(ov.updates, 3)
        self.assertTrue(ov.frames)
        self.assertTrue(ov.events)
        self.assertEqual(ov.events[-1]["state"], "done")
        self.assertIsNotNone(ov.current_frame)
        ov.hide()
        self.assertTrue(ov.hidden)
        ov.show()
        self.assertFalse(ov.hidden)
        ov.stop()
        self.assertFalse(ov.started)
        ov.close()
        ov.close()  # idempotent
        self.assertTrue(ov.closed)
        before = ov.updates
        ov.update(CursorFrame())
        self.assertEqual(ov.updates, before)
        ov.start()
        self.assertFalse(ov.started)

    def test_set_pointer_and_voice(self):
        ov = HeadlessCursorOverlay()
        f = ov.set_pointer(42, 84)
        self.assertEqual((f.x, f.y), (42.0, 84.0))
        f2 = ov.set_voice_level(0.5)
        self.assertAlmostEqual(f2.level, 0.5)


class TestFactoryAndStatus(unittest.TestCase):
    def test_status_without_display(self):
        st = cursor_overlay_status({}, "auto")
        self.assertFalse(st["available"])
        self.assertEqual(st["renderer"], "headless")
        self.assertIn("DISPLAY", st["reason"])
        self.assertFalse(cursor_overlay_available({}, "auto"))

    def test_env_disable_and_wayland(self):
        st = cursor_overlay_status({"DISPLAY": ":0",
                                    "OPENSKYDIVE_CURSOR_OVERLAY": "0"})
        self.assertFalse(st["available"])
        self.assertTrue(st["disabled"])
        st2 = cursor_overlay_status({"DISPLAY": ":0",
                                     "WAYLAND_DISPLAY": "wayland-0"})
        self.assertFalse(st2["available"])
        self.assertIn("Wayland", st2["reason"])

    def test_factory_headless_fallbacks(self):
        ov = create_cursor_overlay(env={})
        self.assertIsInstance(ov, HeadlessCursorOverlay)
        self.assertEqual(ov.name, "headless")
        self.assertIn("fallback", ov.note)
        self.assertTrue(ov.started)

        ov2 = create_cursor_overlay(enabled=False, env={})
        self.assertIsInstance(ov2, HeadlessCursorOverlay)
        self.assertIn("disabled", ov2.note)

        ov3 = create_cursor_overlay(renderer="headless", env={})
        self.assertIn("headless", ov3.note)

        ov4 = create_cursor_overlay(
            enabled="auto", renderer="auto",
            env={"DISPLAY": ":0", "OPENSKYDIVE_CURSOR_OVERLAY": "off"})
        self.assertIsInstance(ov4, HeadlessCursorOverlay)
        self.assertIn("disabled", ov4.note)

    def test_factory_falls_back_when_x11_start_fails(self):
        with mock.patch("openskydive.cursor_overlay.cursor_overlay_status",
                        return_value={
                            "available": True, "renderer": "x11",
                            "display": ":0", "wayland": False, "tkinter": False,
                            "x11": True, "disabled": False, "reason": "ok"}):
            with mock.patch.object(SystemCursorOverlay, "start",
                                   side_effect=BackendUnavailable("no shape")):
                ov = create_cursor_overlay(env={"DISPLAY": ":0"})
        self.assertIsInstance(ov, HeadlessCursorOverlay)
        self.assertIn("no shape", ov.note)

    def test_resolve_alias(self):
        self.assertIs(resolve_cursor_overlay, create_cursor_overlay)


class _FakeFn:
    def __init__(self, ret=None):
        self.calls = []
        self.ret = ret
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        self.calls.append(args)
        return self.ret


class TestClickThrough(unittest.TestCase):
    def _fakes(self):
        x11 = SimpleNamespace(
            XOpenDisplay=_FakeFn(1234),
            XCloseDisplay=_FakeFn(),
            XFlush=_FakeFn(),
        )
        xext = SimpleNamespace(XShapeCombineRectangles=_FakeFn())
        return x11, xext

    def test_sets_empty_input_region_and_bounding(self):
        x11, xext = self._fakes()
        res = apply_click_through(0x42, [(1, 2, 30, 30)],
                                  x11=x11, xext=xext, dpy=77, close=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["shape_input"])
        self.assertTrue(res["shape_bounding"])
        calls = xext.XShapeCombineRectangles.calls
        self.assertEqual(len(calls), 2)
        # bounding shape (kind 0) with 1 rect
        self.assertEqual(calls[0][2], 0)
        self.assertEqual(calls[0][6], 1)
        self.assertIsNotNone(calls[0][5])
        # input shape (kind 2) with 0 rects -> click-through
        self.assertEqual(calls[1][2], 2)
        self.assertIsNone(calls[1][5])
        self.assertEqual(calls[1][6], 0)
        self.assertEqual(calls[1][7], 0)  # ShapeSet
        self.assertEqual(x11.XFlush.calls[0][0], 77)
        self.assertEqual(x11.XCloseDisplay.calls, [])

    def test_opens_and_closes_own_display(self):
        x11, xext = self._fakes()
        res = apply_click_through(9, x11=x11, xext=xext, display_name=":0")
        self.assertTrue(res["ok"])
        self.assertEqual(x11.XOpenDisplay.calls[0][0], b":0")
        self.assertEqual(x11.XCloseDisplay.calls[0][0], 1234)
        self.assertEqual(len(xext.XShapeCombineRectangles.calls), 1)
        self.assertEqual(xext.XShapeCombineRectangles.calls[0][2], 2)

    def test_open_display_failure(self):
        x11, xext = self._fakes()
        x11.XOpenDisplay = _FakeFn(None)
        res = apply_click_through(9, x11=x11, xext=xext)
        self.assertFalse(res["ok"])
        self.assertIn("XOpenDisplay", res["error"])

    def test_exception_closes_display(self):
        x11, xext = self._fakes()

        def boom(*a):
            raise RuntimeError("shape failed")
        xext.XShapeCombineRectangles = boom
        res = apply_click_through(9, x11=x11, xext=xext)
        self.assertFalse(res["ok"])
        self.assertIn("shape failed", res["error"])
        self.assertEqual(x11.XCloseDisplay.calls[0][0], 1234)


class TestRendererAvailability(unittest.TestCase):
    def _no_display_env(self):
        return mock.patch.dict(os.environ, {"DISPLAY": ""}, clear=False)

    def test_system_overlay_requires_display(self):
        with self._no_display_env():
            with self.assertRaises(BackendUnavailable):
                SystemCursorOverlay()

    def test_tk_overlay_requires_display(self):
        with self._no_display_env():
            with self.assertRaises(BackendUnavailable):
                TkCursorOverlay()

    @unittest.skipUnless(os.environ.get("DISPLAY"),
                         "no DISPLAY; X11 smoke skipped")
    def test_x11_smoke_gated(self):
        if os.environ.get("OPENSKYDIVE_TEST_CURSOR_X11") != "1":
            self.skipTest("set OPENSKYDIVE_TEST_CURSOR_X11=1 for live X11 smoke")
        ov = create_cursor_overlay(env=os.environ, renderer="x11")
        try:
            if isinstance(ov, HeadlessCursorOverlay):
                self.skipTest(f"X11 overlay unavailable: {ov.note}")
            ov.note_thinking()
            time.sleep(0.15)
            ov.note_done()
            time.sleep(0.15)
            self.assertGreater(ov.updates, 0)
        finally:
            ov.close()
            self.assertTrue(ov.closed)

    def test_phase_and_frame_defaults(self):
        p = CursorPhase()
        f = CursorFrame()
        self.assertEqual(f.phase, p)
        self.assertTrue(f.visible)
        self.assertEqual(f.state, CursorState.IDLE)


if __name__ == "__main__":
    unittest.main()
