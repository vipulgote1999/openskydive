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

    def test_duration_clamped_monotonic_and_finite(self):
        self.assertEqual(flight_duration(0), 0.06)
        self.assertEqual(flight_duration(1e9), 0.22)
        self.assertEqual(flight_duration(-500), 0.06)
        self.assertEqual(flight_duration(float("nan")), 0.06)
        self.assertEqual(flight_duration(float("inf")), 0.22)
        self.assertEqual(flight_duration(float("-inf")), 0.06)
        self.assertAlmostEqual(flight_duration(200.0), 0.10)
        samples = [0, 10, 50, 100, 200, 440, 1000, 10000]
        durations = [flight_duration(d) for d in samples]
        for prev, cur in zip(durations, durations[1:]):
            self.assertLessEqual(prev, cur)
        for d, dur in zip(samples, durations):
            self.assertGreaterEqual(dur, 0.06)
            self.assertLessEqual(dur, 0.22)
            self.assertTrue(math.isfinite(dur))
            self.assertLess(dur, 0.55, d)
        plan = flight_plan((0.0, 0.0), (600.0, 0.0), at=3.0)
        self.assertEqual(plan["duration"], flight_duration(600.0))

    def test_wait_for_flight_respects_duration_stop_and_timeout(self):
        from openskydive.cursor_overlay import _wait_for_machine_flight
        m = CursorStateMachine()
        m.set_pointer(0.0, 0.0)
        m.handle_event("executed", "", {"kind": "click", "x": 100, "y": 0},
                       now=time.monotonic())
        dur = m._flight["duration"]
        elapsed = _wait_for_machine_flight(m, timeout=1.0)
        self.assertGreaterEqual(elapsed, max(0.0, dur - 0.03))
        self.assertLess(elapsed, 0.55)

        m2 = CursorStateMachine()
        m2.set_pointer(0.0, 0.0)
        m2.handle_event("executed", "", {"kind": "click", "x": 600, "y": 0},
                        now=time.monotonic())
        stop = threading.Event()
        stop.set()
        self.assertLess(_wait_for_machine_flight(m2, stop_event=stop,
                                                 timeout=1.0), 0.1)
        self.assertLess(_wait_for_machine_flight(m2, timeout=0.01), 0.1)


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


# ---------------------------------------------------------------------------
# Own-cursor independence, RGBA/mask visuals, pill/text fitting, hygiene
# ---------------------------------------------------------------------------

from openskydive.cursor_overlay import (  # noqa: E402
    MASK_ALPHA_THRESHOLD,
    ascii_fallback,
    fit_message_text,
    image_mask_rects,
    layout_cursor_frame,
    mask_rects_area,
    mask_rects_bbox,
    mask_rects_contains,
    render_cursor_image,
    should_poll_pointer,
)


def _render_with_origin(frame):
    layout = layout_cursor_frame(frame)
    ox = int(round(frame.x - layout["tip_x"]))
    oy = int(round(frame.y - layout["tip_y"]))
    img = render_cursor_image(frame, layout, ox, oy, frame.x, frame.y)
    return img, layout, image_mask_rects(img)


def _state_frames():
    frames = {}
    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    frames["idle"] = m.tick(1.0)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    m.set_listening(True, 0.7)
    frames["listening"] = m.tick(10.0)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    m.note_thinking()
    frames["thinking"] = m.tick(m._last_now + 0.1)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    m.handle_event("executed", "", {"kind": "click", "x": 600, "y": 200},
                   now=5.0)
    dur = m._flight["duration"]
    frames["working_start"] = m.tick(5.0)
    frames["working_mid"] = m.tick(5.0 + dur * 0.5)
    frames["working_land"] = m.tick(5.0 + dur + 0.03)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    frames["paused"] = m.handle_event("stopped", "Waiting for user", now=10.0)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    m.handle_event("blocked", "Nope — Café 🚀", now=10.0)
    frames["error"] = m.tick(10.06)

    m = CursorStateMachine()
    m.set_pointer(100.0, 100.0)
    m.handle_event("planner-done", "Done ✓", now=10.0)
    frames["done"] = m.tick(10.1)
    return frames


class TestOwnCursorIndependence(unittest.TestCase):
    def test_pointer_query_policy(self):
        self.assertTrue(should_poll_pointer(False, False, False))
        self.assertFalse(should_poll_pointer(False, True, False))
        self.assertFalse(should_poll_pointer(False, False, True))
        self.assertTrue(should_poll_pointer(True, False, False))
        self.assertTrue(should_poll_pointer(True, True, True))

    def test_simulated_pointer_does_not_move_independent_cursor(self):
        m = CursorStateMachine()
        queried = False

        def poll(px, py):
            nonlocal queried
            if not should_poll_pointer(False, queried, m.pointer_known):
                return
            m.set_pointer(px, py)
            queried = True

        # Initial placement comes from exactly one pointer sample.
        poll(100, 120)
        f = m.tick(1.0)
        self.assertEqual((f.x, f.y), (100.0, 120.0))
        # Real pointer moves afterwards; the loop ignores it.
        poll(900, 700)
        f2 = m.tick(1.1)
        self.assertEqual((f2.x, f2.y), (100.0, 120.0))

        # Action target moves the own cursor to the target and holds there.
        m.handle_event("executed", "", {"kind": "click", "x": 300, "y": 220},
                       now=2.0)
        dur = m._flight["duration"]
        landed = m.tick(2.0 + dur + 0.02)
        self.assertEqual((landed.x, landed.y), (300.0, 220.0))
        poll(900, 700)
        held = m.tick(2.0 + dur + 0.5)
        self.assertEqual((held.x, held.y), (300.0, 220.0))

    def test_track_pointer_true_still_follows_pointer(self):
        m = CursorStateMachine()
        queried = False

        def poll(px, py):
            nonlocal queried
            if not should_poll_pointer(True, queried, m.pointer_known):
                return
            m.set_pointer(px, py)
            queried = True

        poll(50, 60)
        self.assertEqual((m.tick(1.0).x, m.frame.y), (50.0, 60.0))
        poll(400, 300)
        f = m.tick(1.1)
        self.assertEqual((f.x, f.y), (400.0, 300.0))

    def test_machine_holds_landing_position_in_non_action_states(self):
        m = CursorStateMachine()
        m.set_pointer(10.0, 10.0)
        start = m.handle_event("executed", "",
                               {"kind": "click", "x": 210, "y": 110},
                               now=5.0)
        self.assertEqual((start.x, start.y), (10.0, 10.0))
        dur = m._flight["duration"]
        mid = m.tick(5.0 + dur * 0.5)
        self.assertGreater(mid.x, 10.0)
        self.assertLess(mid.x, 210.0)
        landed = m.tick(5.0 + dur + 0.01)
        self.assertEqual((landed.x, landed.y), (210.0, 110.0))
        done = m.handle_event("planner-done", "ok", now=5.0 + dur + 0.1)
        self.assertEqual(done.state, CursorState.DONE)
        self.assertEqual((done.x, done.y), (210.0, 110.0))
        idle = m.tick(5.0 + dur + 0.1 + m.done_timeout + 0.1)
        self.assertEqual(idle.state, CursorState.IDLE)
        self.assertEqual((idle.x, idle.y), (210.0, 110.0))

    def test_action_without_coords_keeps_own_position(self):
        m = CursorStateMachine()
        m.set_pointer(10.0, 10.0)
        m.handle_event("executed", "", {"kind": "click", "x": 150, "y": 90},
                       now=5.0)
        dur = m._flight["duration"]
        m.tick(5.0 + dur + 0.01)
        frame = m.handle_event("executed", "", {"kind": "move"}, now=6.0)
        self.assertEqual(frame.state, CursorState.WORKING)
        self.assertEqual(frame.target, None)
        held = m.tick(6.2)
        self.assertEqual((held.x, held.y), (150.0, 90.0))

    def test_track_pointer_ctor_env_and_factory(self):
        from openskydive.cursor_overlay import (
            TkCursorOverlay, create_cursor_overlay, _HOTSPOT)
        with mock.patch.dict(os.environ, {"DISPLAY": ":99"}, clear=False):
            os.environ.pop("OPENSKYDIVE_CURSOR_TRACK_POINTER", None)
            ov = SystemCursorOverlay()
            self.assertFalse(ov.track_pointer)
            ov_hot = SystemCursorOverlay()
            self.assertEqual(ov_hot.hotspot, _HOTSPOT)
            self.assertTrue(SystemCursorOverlay(track_pointer=True).track_pointer)
            os.environ["OPENSKYDIVE_CURSOR_TRACK_POINTER"] = "1"
            self.assertTrue(SystemCursorOverlay().track_pointer)
            os.environ["OPENSKYDIVE_CURSOR_TRACK_POINTER"] = "0"
            try:
                self.assertFalse(TkCursorOverlay().track_pointer)
                self.assertTrue(TkCursorOverlay(track_pointer=True).track_pointer)
            except BackendUnavailable:
                pass
            os.environ.pop("OPENSKYDIVE_CURSOR_TRACK_POINTER", None)
        st = {"available": True, "renderer": "x11", "display": ":0",
              "wayland": False, "tkinter": False, "x11": True,
              "disabled": False, "reason": "ok"}
        with mock.patch("openskydive.cursor_overlay.cursor_overlay_status",
                        return_value=st), \
                mock.patch.object(SystemCursorOverlay, "start",
                                  return_value=True):
            ov2 = create_cursor_overlay(
                env={"DISPLAY": ":0",
                     "OPENSKYDIVE_CURSOR_TRACK_POINTER": "1"})
            ov3 = create_cursor_overlay(
                env={"DISPLAY": ":0"}, track_pointer=True)
        self.assertIsInstance(ov2, SystemCursorOverlay)
        self.assertTrue(ov2.track_pointer)
        self.assertTrue(ov3.track_pointer)

    def test_click_pulse_starts_at_landing_and_trail_has_samples(self):
        m = CursorStateMachine()
        m.set_pointer(0.0, 0.0)
        m.handle_event("executed", "", {"kind": "click", "x": 600, "y": 100},
                       now=5.0)
        dur = m._flight["duration"]
        self.assertGreater(dur, 0.05)
        self.assertLessEqual(dur, 0.22)
        mid = m.tick(5.0 + dur * 0.5)
        self.assertEqual(mid.click_pulse, 0.0)
        self.assertGreater(len(mid.trail), 4)
        self.assertGreater(mid.trail[0][2], mid.trail[-1][2])
        self.assertNotEqual(mid.tilt, 0.0)
        arrived = m.tick(5.0 + dur + 0.01)
        self.assertGreater(arrived.click_pulse, 0.0)
        self.assertEqual((arrived.x, arrived.y), (600.0, 100.0))
        after = m.tick(5.0 + dur + 0.4)
        self.assertEqual(after.click_pulse, 0.0)

    def test_error_shake_short_horizontal_decay(self):
        m = CursorStateMachine(error_shake=0.6)
        m.handle_event("blocked", "no", now=10.0)
        f1 = m.tick(10.06)
        self.assertNotEqual(f1.shake[0], 0.0)
        self.assertEqual(f1.shake[1], 0.0)
        f2 = m.tick(10.65)
        self.assertEqual(f2.shake, (0.0, 0.0))
        # ring pulse decays along the shake window
        self.assertGreater(m.tick(10.0).phase.ring_scale, 1.0)


class TestCursorVisuals(unittest.TestCase):
    def test_all_states_have_transparent_corners_and_no_dark_backdrop(self):
        frames = _state_frames()
        for name, frame in frames.items():
            with self.subTest(state=name):
                img, layout, rects = _render_with_origin(frame)
                self.assertEqual(img.mode, "RGBA")
                corners = [(0, 0), (img.width - 1, 0),
                           (0, img.height - 1),
                           (img.width - 1, img.height - 1)]
                for pt in corners:
                    self.assertEqual(img.getpixel(pt)[3], 0, (name, pt))
                    self.assertFalse(mask_rects_contains(rects, *pt))
                alpha = img.getchannel("A").tobytes()
                transparent = sum(1 for a in alpha if a == 0)
                self.assertGreater(transparent, len(alpha) * 0.5, name)
                self.assertLess(mask_rects_area(rects),
                                img.width * img.height * 0.5, name)
                bbox = mask_rects_bbox(rects)
                self.assertIsNotNone(bbox)
                bx, by, bw, bh = bbox
                self.assertGreaterEqual(bx, 0)
                self.assertGreaterEqual(by, 0)
                self.assertLessEqual(bx + bw, img.width)
                self.assertLessEqual(by + bh, img.height)
                # Any near-black opaque pixels belong only to the capsule
                # interior (dark surface); nothing dark is painted around it.
                pill = layout.get("pill")
                px = img.load()
                dark_outside = 0
                for yy in range(img.height):
                    for xx in range(img.width):
                        r, g, b, a = px[xx, yy]
                        if a > 128 and r < 32 and g < 32 and b < 32:
                            if pill and (pill["x"] <= xx <= pill["x"] + pill["w"]
                                         and pill["y"] <= yy <= pill["y"] + pill["h"]):
                                continue
                            dark_outside += 1
                self.assertEqual(dark_outside, 0, name)

    def test_idle_mask_is_tight_small_drop_no_disc(self):
        frames = _state_frames()
        img, layout, rects = _render_with_origin(frames["idle"])
        bbox = mask_rects_bbox(rects)
        self.assertIsNotNone(bbox)
        bx, by, bw, bh = bbox
        self.assertLess(bw, 48)
        self.assertLess(bh, 48)
        self.assertLess(mask_rects_area(rects), 1500)
        self.assertEqual(layout["width"], 96)
        self.assertEqual(layout["height"], 96)
        # Body center painted; old circular blob corners are transparent.
        self.assertTrue(mask_rects_contains(rects, 48, 48))
        for pt in ((8, 12), (12, 20), (20, 10), (54, 14), (6, 45)):
            self.assertFalse(mask_rects_contains(rects, *pt), pt)
            self.assertEqual(img.getpixel(pt)[3], 0, pt)
        # Coral center + white rim/highlight + antialiased partial alpha.
        r, g, b, a = img.getpixel((48, 48))
        self.assertGreater(a, 240)
        self.assertGreater(r, 200)
        self.assertLess(b, 130)
        whiteish = 0
        partial = 0
        for yy in range(by, by + bh):
            for xx in range(bx, bx + bw):
                pr, pg, pb, pa = img.getpixel((xx, yy))
                if pa > 200 and pr > 240 and pg > 232 and pb > 220:
                    whiteish += 1
                if 0 < pa < 255:
                    partial += 1
        self.assertGreater(whiteish, 20)
        self.assertGreater(partial, 10)

    def test_listening_rings_body_and_pill_in_mask(self):
        frames = _state_frames()
        frame = frames["listening"]
        img, layout, rects = _render_with_origin(frame)
        self.assertEqual(layout["message"], "Listening")
        pill = layout["pill"]
        self.assertIsNotNone(pill)
        self.assertTrue(mask_rects_contains(
            rects, pill["x"] + pill["w"] // 2,
            pill["y"] + pill["h"] // 2))
        self.assertTrue(mask_rects_contains(rects, 48, 48))
        # Rings extend well outside the body silhouette (ignore capsule area).
        cx, cy = layout["body_cx"], layout["body_cy"]
        py0 = pill["y"] - 1
        py1 = pill["y"] + pill["h"] + 1
        maxd = 0.0
        for (rx, ry, rw, rh) in rects:
            if py0 <= ry <= py1:
                continue
            for xx in (rx, rx + rw - 1):
                d = math.hypot(xx - cx, ry + 0.5 - cy)
                if d > maxd:
                    maxd = d
        self.assertGreater(maxd, 16.5)
        self.assertLess(maxd, 35.0)
        # Body stays coral, not a washed-out pale orange.
        self.assertEqual(frame.color, "#FF6233")
        r, g, b, _ = img.getpixel((int(round(cx)), int(round(cy))))
        self.assertGreater(r, 200)
        self.assertLess(b, 140)

    def test_done_glyph_and_burst_ring_visible(self):
        frames = _state_frames()
        frame = frames["done"]
        img, layout, rects = _render_with_origin(frame)
        cx, cy = layout["body_cx"], layout["body_cy"]
        self.assertEqual(frame.icon, "check")
        self.assertGreater(frame.ring_scale, 1.0)
        # White check mark centered on the green drop.
        cr, cg, cb, ca = img.getpixel((int(round(cx - 1.5)),
                                       int(round(cy + 4.0))))
        self.assertGreater(min(cr, cg, cb), 210)
        self.assertGreater(ca, 230)
        # Green body outside the glyph.
        r, g, b, _ = img.getpixel((int(round(cx)), int(round(cy - 9))))
        self.assertGreater(g, 120)
        self.assertGreater(g, r + 20)
        # Burst ring extends beyond the body silhouette (ignore capsule area).
        pill = layout.get("pill")
        maxd = 0.0
        for (rx, ry, rw, rh) in rects:
            if pill and pill["y"] - 1 <= ry <= pill["y"] + pill["h"] + 1:
                continue
            for xx in (rx, rx + rw - 1):
                maxd = max(maxd, math.hypot(xx - cx, ry + 0.5 - cy))
        self.assertGreater(maxd, 16.5)
        self.assertLess(maxd, 33.0)

    def test_paused_bars_centered_white_on_amber(self):
        frames = _state_frames()
        img, layout, _rects = _render_with_origin(frames["paused"])
        cx, cy = layout["body_cx"], layout["body_cy"]
        for dx in (-4.4, 4.4):
            r, g, b, a = img.getpixel((int(round(cx + dx)),
                                       int(round(cy))))
            self.assertGreater(min(r, g, b), 210)
            self.assertGreater(a, 220)
        # body amber above the bars
        r, g, b, _ = img.getpixel((int(round(cx)), int(round(cy - 9))))
        self.assertGreater(r, 190)
        self.assertGreater(g, 110)
        self.assertLess(b, 90)

    def test_error_bang_centered_white_and_horizontal_shake(self):
        frames = _state_frames()
        frame = frames["error"]
        self.assertNotEqual(frame.shake[0], 0.0)
        self.assertEqual(frame.shake[1], 0.0)
        img, layout, _rects = _render_with_origin(frame)
        cx = layout["body_cx"] + frame.shake[0]
        cy = layout["body_cy"] + frame.shake[1]
        r, g, b, a = img.getpixel((int(round(cx)), int(round(cy - 3))))
        self.assertGreater(min(r, g, b), 210)
        self.assertGreater(a, 220)
        # red body color around the glyph
        r2, g2, b2, _ = img.getpixel((int(round(cx - 8)),
                                      int(round(cy + 2))))
        self.assertGreater(r2, 170)
        self.assertGreater(r2, g2 + 50)

    def test_thinking_three_centered_dots_inside_body(self):
        frames = _state_frames()
        img, layout, _rects = _render_with_origin(frames["thinking"])
        cx, cy = layout["body_cx"], layout["body_cy"]
        for off in (-7.0, 0.0, 7.0):
            r, g, b, a = img.getpixel((int(round(cx + off)),
                                       int(round(cy))))
            self.assertGreater(min(r, g, b), 200, off)
            self.assertGreater(a, 200)
        # Dots are inside the body silhouette (not orbiting off-window).
        self.assertGreater(math.hypot(7.0, 0.0), 0)
        self.assertTrue(mask_rects_contains(
            _rects, int(round(cx + 7)), int(round(cy))))

    def test_working_flight_trail_tilt_pulse_and_target(self):
        frames = _state_frames()
        mid = frames["working_mid"]
        self.assertIsNotNone(mid.target)
        self.assertNotEqual(mid.tilt, 0.0)
        self.assertTrue(mid.trail)
        img, layout, rects = _render_with_origin(mid)
        self.assertEqual(img.mode, "RGBA")
        # Mid-flight trail dots behind the drop add painted pixels.
        self.assertGreater(mask_rects_area(rects), 500)
        landed = frames["working_land"]
        self.assertGreater(landed.click_pulse, 0.0)
        img2, layout2, rects2 = _render_with_origin(landed)
        cx, cy = layout2["body_cx"], layout2["body_cy"]
        pill2 = layout2.get("pill")
        maxd = 0.0
        for (rx, ry, rw, rh) in rects2:
            if pill2 and pill2["y"] - 1 <= ry <= pill2["y"] + pill2["h"] + 1:
                continue
            for xx in (rx, rx + rw - 1):
                maxd = max(maxd, math.hypot(xx - cx, ry + 0.5 - cy))
        self.assertGreater(maxd, 16.5)
        # Target reticle near the drop tip is painted at landing.
        r, g, b, a = img2.getpixel((int(round(cx)), int(round(cy - 12))))
        self.assertGreater(a, 100)

    def test_mask_threshold_excludes_low_alpha_glow(self):
        frames = _state_frames()
        img, _layout, rects = _render_with_origin(frames["idle"])
        low_alpha = 0
        leaked = 0
        for yy in range(img.height):
            for xx in range(img.width):
                a = img.getpixel((xx, yy))[3]
                if 4 <= a <= MASK_ALPHA_THRESHOLD:
                    low_alpha += 1
                    if mask_rects_contains(rects, xx, yy):
                        leaked += 1
        self.assertGreater(low_alpha, 0)  # soft glow exists for ARGB
        self.assertEqual(leaked, 0)       # but never expands the 1-bit mask


class TestMessagePillAndUnicode(unittest.TestCase):
    def test_ascii_fallback_no_question_mark_substitution(self):
        out = ascii_fallback("Café — … ✓ 🚀 日本語")
        self.assertNotIn("?", out)
        self.assertIn("Cafe", out)
        self.assertIn("-", out)
        self.assertIn("...", out)
        self.assertNotIn("🚀", out)
        self.assertNotIn("✓", out)
        only_emoji = ascii_fallback("🚀🔥")
        self.assertEqual(only_emoji, "")
        self.assertNotIn("?", only_emoji)

    def test_fit_message_text_word_safe_width_and_unicode(self):
        measure = lambda s: len(s) * 8.0
        original = "The quick brown fox jumps over the lazy dog"
        out = fit_message_text(original, 160, measure, max_chars=48)
        self.assertLessEqual(measure(out), 160)
        self.assertTrue(out.endswith("..."))
        content = out[:-3]
        self.assertTrue(original.startswith(content))
        self.assertEqual(original[len(content)], " ")
        # Single long token truncates at the char boundary.
        token = "A" * 80
        out2 = fit_message_text(token, 200, measure, max_chars=48)
        self.assertLessEqual(len(out2), 48)
        self.assertLessEqual(measure(out2), 200)
        self.assertTrue(out2.endswith("..."))
        # Unicode message transforms cleanly to ASCII with ellipsis.
        out3 = fit_message_text("Résumé 🚀 — " + "é" * 80, 200, measure)
        self.assertNotIn("?", out3)
        self.assertNotIn("é", out3)
        self.assertLessEqual(measure(out3), 200)
        self.assertTrue(out3.endswith("..."))
        self.assertEqual(fit_message_text("", 100, measure), "")

    def test_pill_layout_capsule_padding_and_measured_text(self):
        measure = lambda s: len(s) * 8.0
        m = CursorStateMachine()
        m.note_paused("The quick brown fox jumps over the lazy dog")
        frame = m.tick()
        layout = layout_cursor_frame(frame, measure)
        pill = layout["pill"]
        self.assertIsNotNone(pill)
        self.assertEqual(pill["h"], 28)
        self.assertEqual(pill["radius"], 14.0)
        self.assertGreater(layout["height"], 96)
        self.assertLessEqual(pill["w"], 260)
        self.assertGreaterEqual(pill["w"], 84)
        self.assertTrue(pill["text"].endswith("..."))
        self.assertLessEqual(pill["text_w"], 260 - 22 - 12 + 0.01)
        self.assertLessEqual(pill["text_x"] + pill["text_w"],
                             pill["x"] + pill["w"] - 10.5)
        self.assertAlmostEqual(pill["y"] - layout["body_cy"], 22.0,
                               places=5)
        self.assertLessEqual(pill["y"] + pill["h"] + 10,
                             layout["height"])
        self.assertGreaterEqual(pill["x"], 8)
        self.assertLessEqual(pill["x"] + pill["w"], layout["width"] - 8)
        # No message -> compact drop only.
        plain = layout_cursor_frame(CursorFrame(message=""), measure)
        self.assertIsNone(plain["pill"])
        self.assertEqual((plain["width"], plain["height"]), (96, 96))

    def test_pill_render_capsule_rounded_no_box_and_unicode(self):
        m = CursorStateMachine()
        m.set_pointer(100.0, 100.0)
        m.note_done("Done ✓ — Café")
        frame = m.tick()
        img, layout, rects = _render_with_origin(frame)
        pill = layout["pill"]
        self.assertIsNotNone(pill)
        self.assertEqual(layout["message"], "Done - Cafe")
        self.assertNotIn("?", layout["message"])
        # Capsule corner is transparent/outside mask; center is masked.
        corner = (pill["x"], pill["y"])
        self.assertEqual(img.getpixel(corner)[3], 0)
        self.assertFalse(mask_rects_contains(rects, *corner))
        center = (pill["x"] + pill["w"] // 2, pill["y"] + pill["h"] // 2)
        self.assertTrue(mask_rects_contains(rects, *center))
        self.assertGreater(img.getpixel(center)[3], 200)
        # Pill has rounded capsule ends at mid-height.
        mid_left = (pill["x"] + 1, pill["y"] + pill["h"] // 2)
        self.assertTrue(mask_rects_contains(rects, *mid_left))

    def test_providers_window_lister_filters_own_overlay(self):
        from openskydive.providers import _windows_context
        wins = [{"id": "1", "title": "Calc"},
                {"id": "2", "title": "OpenSkydive Cursor"},
                {"id": "3", "title": "openskydive cursor overlay"},
                {"id": "4", "title": "Terminal"}]
        self.assertEqual(_windows_context(lambda: wins),
                         "Open windows: Calc | Terminal")
        self.assertEqual(
            _windows_context(lambda: ["OpenSkydive Cursor", "Editor"]),
            "Open windows: Editor")


if __name__ == "__main__":
    unittest.main()
