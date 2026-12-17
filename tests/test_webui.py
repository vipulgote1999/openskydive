import http.client
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.session import AgentSession, Event, SessionConfig, SessionResult
from openskydive.webui import (
    MAX_BODY,
    WebUiController,
    WebUiServer,
    run_web_gui,
    web_assets_ready,
)


class FakeSession:
    def __init__(self, delay=0.0, fail=False, would_execute=None):
        self.delay = delay
        self.fail = fail
        self.would_execute = list(would_execute or [])
        self.runs = []
        self.stopped = 0
        self.speeds = []
        self.steers = []
        self.state = "idle"
        self.listening_level = None
        self.listening_active = False
        self.event_listener = None
        self.provider = type("P", (), {
            "name": "openai-compatible", "model": "test-model",
            "api_key": "sk-test-fixture-key"})()
        self.input_backend = type("B", (), {"name": "synthetic"})()
        self.config = type("C", (), {"cursor_speed": 1.0})()

    def run_instruction(self, text, input_mode="text"):
        self.runs.append((text, input_mode))
        if self.fail:
            raise RuntimeError("boom")
        if self.delay:
            time.sleep(self.delay)
        if callable(self.event_listener):
            self.event_listener(Event("executed", "risk=0", "click x=10 y=20", {"x": 10, "y": 20}))
        return SessionResult(instruction=text, executed=["click x=10 y=20"],
                             would_execute=list(self.would_execute))

    def stop(self):
        self.stopped += 1

    def set_cursor_speed(self, speed):
        self.speeds.append(speed)
        self.config.cursor_speed = speed

    def queue_steer(self, text):
        self.steers.append(text)
        return len(self.steers)


class ConfirmSession(FakeSession):
    """FakeSession whose risky action calls guard.confirmer()."""

    def __init__(self, timeout=0.6):
        super().__init__()
        self.confirmed = []
        self.guard = SimpleNamespace(confirmer=lambda action: False)
        self.config = SimpleNamespace(cursor_speed=1.0, confirm_via_ui=True,
                                      confirm_timeout_s=timeout)

    def run_instruction(self, text, input_mode="text"):
        action = Action("send_message", {"text": "hi"}, "test")
        approved = bool(self.guard.confirmer(action))
        self.confirmed.append(approved)
        return SessionResult(
            instruction=text,
            executed=[action.describe()] if approved else [],
            denied=[] if approved else [action.describe()],
        )


class GuardedConfirmSession(FakeSession):
    """ConfirmSession variant whose guard emits a denied-risky event."""

    def __init__(self, timeout=0.15):
        super().__init__()
        self.config = SimpleNamespace(cursor_speed=1.0, confirm_via_ui=True,
                                      confirm_timeout_s=timeout)

        def _authorize(action):
            if not self.guard.confirmer(action):
                raise PermissionError(
                    f"risky action not confirmed: {action.describe()}")

        self.guard = SimpleNamespace(confirmer=lambda action: False,
                                     authorize=_authorize)

    def run_instruction(self, text, input_mode="text"):
        action = Action("send_message", {"text": "hi"}, "test")
        try:
            self.guard.authorize(action)
        except PermissionError as exc:
            if callable(self.event_listener):
                self.event_listener(
                    Event("denied-risky", str(exc), action.describe()))
        return SessionResult(instruction=text, denied=[action.describe()])


class InnerTypeErrorSession(FakeSession):
    """Raises TypeError inside run_instruction; must never be replayed."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def run_instruction(self, text, input_mode="text"):
        self.calls += 1
        self.runs.append((text, input_mode))
        raise TypeError("inner failure")


class LegacySession(FakeSession):
    def run_instruction(self, text):
        self.runs.append((text, "text"))
        return SessionResult(instruction=text, executed=[])


class BlockingModeSession(FakeSession):
    def __init__(self):
        super().__init__(delay=0.05)
        self.mode_entered = threading.Event()
        self.mode_release = threading.Event()
        self.mode_applied = []
        self.config = SimpleNamespace(cursor_speed=1.0, mode="drive")

    def set_mode(self, mode):
        self.mode_entered.set()
        self.mode_release.wait(2.0)
        self.mode_applied.append(mode)
        self.config.mode = mode
        return mode


class TestSessionEventListener(unittest.TestCase):
    def test_event_listener_receives_live_events_and_failures_are_swallowed(self):
        session = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(), MockProvider(),
            overlay=HeadlessOverlay(), config=SessionConfig(fps=20))
        seen = []
        session.event_listener = lambda ev: seen.append(ev.kind)
        session.run_instruction("click at 42,77")
        self.assertIn("instruction", seen)
        self.assertIn("executed", seen)
        self.assertIn("planner-done", seen)

        def explode(_ev):
            raise RuntimeError("listener failure must not break the loop")

        session.event_listener = explode
        session.run_instruction("click at 42,77")
        self.assertIn("click", session.history[-1])


class TestWebUiController(unittest.TestCase):
    def test_submit_captures_live_events_and_finishes_turn(self):
        s = FakeSession()
        ctl = WebUiController(s)
        q = ctl.subscribe()
        ok, err = ctl.submit("click the thing")
        self.assertTrue(ok, err)
        deadline = time.time() + 2
        kinds = []
        while time.time() < deadline:
            try:
                kinds.append(q.get(timeout=0.1)["type"])
            except Exception:
                pass
            if not ctl.running and "turn_finished" in kinds:
                break
        snap = ctl.snapshot()
        self.assertEqual(len(snap["turns"]), 1)
        turn = snap["turns"][0]
        self.assertEqual(turn["instruction"], "click the thing")
        self.assertEqual(turn["status"], "done")
        self.assertEqual(turn["summary"], "Done (1 executed)")
        self.assertEqual(turn["executed"], ["click x=10 y=20"])
        self.assertEqual(turn["events"][0]["kind"], "executed")
        self.assertGreater(turn["events"][0]["ts"], 1_000_000_000)
        self.assertIn("turn_started", kinds)
        self.assertIn("event", kinds)
        self.assertIn("turn_finished", kinds)
        self.assertEqual(s.runs, [("click the thing", "text")])

    def test_submit_rejects_empty_and_concurrent_runs(self):
        s = FakeSession(delay=0.2)
        ctl = WebUiController(s)
        ok, err = ctl.submit("  ")
        self.assertFalse(ok)
        self.assertIn("empty", err.lower())
        self.assertTrue(ctl.submit("first")[0])
        ok, err = ctl.submit("second")
        self.assertFalse(ok)
        self.assertIn("already", err.lower())
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)

    def test_failed_run_is_reported_as_error_turn(self):
        ctl = WebUiController(FakeSession(fail=True))
        self.assertTrue(ctl.submit("do it")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        turn = ctl.snapshot()["turns"][0]
        self.assertEqual(turn["status"], "error")
        self.assertIn("boom", turn["summary"])
        self.assertIn("boom", turn["error"])

    def test_steer_stop_and_speed(self):
        s = FakeSession(delay=0.25)
        ctl = WebUiController(s)
        ok, err = ctl.steer("stop that")
        self.assertFalse(ok)
        self.assertIn("No task", err)
        self.assertTrue(ctl.submit("work")[0])
        ok, err = ctl.steer("try the menu instead")
        self.assertTrue(ok, err)
        self.assertEqual(s.steers, ["try the menu instead"])
        ctl.stop()
        self.assertEqual(s.stopped, 1)
        self.assertEqual(ctl.set_speed("99"), 10.0)
        self.assertEqual(s.speeds, [10.0])
        with self.assertRaises(ValueError):
            ctl.set_speed("fast")
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)

    def test_set_mode_updates_state_and_dry_run_turn_tracks_previews(self):
        s = FakeSession(would_execute=["click x=9 y=9"])
        ctl = WebUiController(s)
        self.assertEqual(ctl.state()["mode"], "drive")
        self.assertEqual(ctl.set_mode("dry-run"), "dry-run")
        self.assertEqual(ctl.state()["mode"], "dry-run")
        with self.assertRaises(ValueError):
            ctl.set_mode("turbo")
        self.assertTrue(ctl.submit("click the thing")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        turn = ctl.snapshot()["turns"][0]
        self.assertEqual(turn["wouldExecute"], ["click x=9 y=9"])
        self.assertTrue(turn["executed"])
        # Mode is locked while a task is running.
        s2 = FakeSession(delay=0.25)
        ctl2 = WebUiController(s2)
        self.assertTrue(ctl2.submit("work")[0])
        with self.assertRaises(ValueError):
            ctl2.set_mode("guide")
        deadline = time.time() + 2
        while ctl2.running and time.time() < deadline:
            time.sleep(0.01)

    def test_confirmation_card_approve_deny_timeout_and_stop(self):
        # Approve path
        s = ConfirmSession()
        ctl = WebUiController(s)
        q = ctl.subscribe()
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        req = None
        while time.time() < deadline:
            try:
                msg = q.get(timeout=0.05)
            except Exception:
                msg = None
            if msg and msg.get("type") == "confirm_request":
                req = msg["request"]
                break
        self.assertIsNotNone(req)
        self.assertEqual(req["kind"], "send_message")
        self.assertIn("send_message", req["action"])
        self.assertEqual(ctl.snapshot()["pendingConfirm"]["id"], req["id"])
        ok, err = ctl.confirm("wrong-id", True)
        self.assertFalse(ok)
        self.assertIn("match", err)
        ok, err = ctl.confirm(req["id"], True)
        self.assertTrue(ok, err)
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.confirmed, [True])
        self.assertEqual(ctl.snapshot()["turns"][0]["status"], "done")
        self.assertIsNone(ctl.snapshot()["pendingConfirm"])
        kinds = []
        while not q.empty():
            kinds.append(q.get_nowait()["type"])
        self.assertIn("confirm_resolved", kinds)

        # Timeout auto-denies
        s2 = ConfirmSession(timeout=0.15)
        ctl2 = WebUiController(s2)
        self.assertTrue(ctl2.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl2.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s2.confirmed, [False])
        self.assertEqual(ctl2.snapshot()["turns"][0]["status"], "blocked")
        self.assertNotIn("Done",
                         ctl2.snapshot()["turns"][0]["summary"])
        self.assertEqual(ctl2.snapshot()["turns"][0]["denied"],
                         ["send_message text='hi'"])

        # Stop while waiting unblocks as denied
        s3 = ConfirmSession(timeout=5.0)
        ctl3 = WebUiController(s3)
        self.assertTrue(ctl3.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl3.snapshot()["pendingConfirm"] is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(ctl3.snapshot()["pendingConfirm"])
        ctl3.stop()
        deadline = time.time() + 1
        while ctl3.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(ctl3.running)
        self.assertEqual(s3.confirmed, [False])

    def test_stop_permanently_denies_pending_approval_and_late_confirm_rejected(self):
        s = ConfirmSession(timeout=5.0)
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl.snapshot()["pendingConfirm"] is None and time.time() < deadline:
            time.sleep(0.01)
        req = ctl.snapshot()["pendingConfirm"]
        self.assertIsNotNone(req)
        ctl.stop()
        self.assertIsNone(ctl.snapshot()["pendingConfirm"])
        ok, err = ctl.confirm(req["id"], True)
        self.assertFalse(ok)
        self.assertIn("No approval", err)
        # A second late attempt is equally rejected.
        ok, err = ctl.confirm(req["id"], True)
        self.assertFalse(ok)
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(ctl.running)
        self.assertEqual(s.confirmed, [False])

    def test_confirm_after_resolution_is_rejected(self):
        s = ConfirmSession(timeout=5.0)
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl.snapshot()["pendingConfirm"] is None and time.time() < deadline:
            time.sleep(0.01)
        req_id = ctl.snapshot()["pendingConfirm"]["id"]
        self.assertTrue(ctl.confirm(req_id, True)[0])
        ok, err = ctl.confirm(req_id, False)
        self.assertFalse(ok)
        self.assertIn("No approval", err)
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.confirmed, [True])

    def test_confirmation_ids_are_unpredictable_unique_and_fields_structured(self):
        s = ConfirmSession(timeout=5.0)
        ctl = WebUiController(s)
        q = ctl.subscribe()
        ids = []
        try:
            for _ in range(2):
                self.assertTrue(ctl.submit("send hi")[0])
                deadline = time.time() + 2
                pending = None
                while time.time() < deadline:
                    pending = ctl.snapshot()["pendingConfirm"]
                    if pending is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(pending)
                self.assertEqual(pending["confirm_id"], pending["id"])
                self.assertRegex(pending["id"], r"^confirm-[A-Za-z0-9_-]{8,}$")
                self.assertFalse(re.fullmatch(r"confirm-\d+", pending["id"]))
                self.assertEqual(pending["kind"], "send_message")
                self.assertIn("send_message", pending["action"])
                self.assertTrue(pending["reason"])
                self.assertEqual(pending["source"], "webui")
                self.assertEqual(pending["timeout_s"], 5.0)
                self.assertEqual(pending["timeoutSeconds"], 5.0)
                self.assertGreater(pending["requestedAt"], 1_000_000_000)
                ids.append(pending["id"])
                ok, err = ctl.confirm(pending["id"], False)
                self.assertTrue(ok, err)
                deadline = time.time() + 2
                while ctl.running and time.time() < deadline:
                    time.sleep(0.01)
            self.assertNotEqual(ids[0], ids[1])
            messages = []
            while not q.empty():
                messages.append(q.get_nowait())
            requests = [m for m in messages
                        if m.get("type") == "confirm_request"]
            resolved = [m for m in messages
                        if m.get("type") == "confirm_resolved"]
            self.assertEqual(len(requests), 2)
            self.assertEqual(len(resolved), 2)
            for msg, req_id in zip(resolved, ids):
                self.assertEqual(msg["requestId"], req_id)
                self.assertEqual(msg["confirm_id"], req_id)
                self.assertFalse(msg["approved"])
                self.assertEqual(msg["reason"], "denied by user")
                self.assertEqual(msg["source"], "webui")
                self.assertFalse(msg["timed_out"])
                self.assertFalse(msg["timedOut"])
            for msg, req_id in zip(requests, ids):
                self.assertEqual(msg["request"]["confirm_id"], req_id)
                self.assertEqual(msg["request"]["source"], "webui")
                self.assertEqual(msg["request"]["timeout_s"], 5.0)
        finally:
            ctl.close()

    def test_timeout_resolved_event_has_reason_and_structured_fields(self):
        s = ConfirmSession(timeout=0.1)
        ctl = WebUiController(s)
        q = ctl.subscribe()
        try:
            self.assertTrue(ctl.submit("send hi")[0])
            deadline = time.time() + 2
            while ctl.running and time.time() < deadline:
                time.sleep(0.01)
            messages = []
            while not q.empty():
                messages.append(q.get_nowait())
            reqs = [m for m in messages
                    if m.get("type") == "confirm_request"]
            resolved = [m for m in messages
                        if m.get("type") == "confirm_resolved"]
            self.assertEqual(len(reqs), 1)
            self.assertEqual(len(resolved), 1)
            msg = resolved[0]
            req_id = reqs[0]["request"]["confirm_id"]
            self.assertEqual(req_id, reqs[0]["request"]["id"])
            self.assertEqual(msg["requestId"], req_id)
            self.assertEqual(msg["confirm_id"], req_id)
            self.assertFalse(msg["approved"])
            self.assertTrue(msg["timed_out"])
            self.assertTrue(msg["timedOut"])
            self.assertEqual(msg["reason"], "approval timed out")
            self.assertEqual(msg["source"], "timeout")
            self.assertIsNone(ctl.snapshot()["pendingConfirm"])
        finally:
            ctl.close()

    def test_close_while_pending_denies_and_rejects_late_confirm(self):
        s = ConfirmSession(timeout=5.0)
        ctl = WebUiController(s)
        q = ctl.subscribe()
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        pending = None
        while time.time() < deadline:
            pending = ctl.snapshot()["pendingConfirm"]
            if pending is not None:
                break
            time.sleep(0.01)
        self.assertIsNotNone(pending)
        ctl.close()
        self.assertIsNone(ctl.snapshot()["pendingConfirm"])
        ok, err = ctl.confirm(pending["id"], True)
        self.assertFalse(ok)
        self.assertIn("No approval", err)
        deadline = time.time() + 2
        while not s.confirmed and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.confirmed, [False])
        messages = []
        while not q.empty():
            messages.append(q.get_nowait())
        resolved = [m for m in messages
                    if isinstance(m, dict)
                    and m.get("type") == "confirm_resolved"]
        self.assertEqual(len(resolved), 1)
        self.assertFalse(resolved[0]["approved"])
        self.assertEqual(resolved[0]["reason"], "approval denied by close")
        self.assertEqual(resolved[0]["source"], "close")
        self.assertFalse(resolved[0]["timed_out"])
        self.assertEqual(resolved[0]["confirm_id"], pending["id"])

    def test_closed_controller_confirmation_denies_without_pending(self):
        ctl = WebUiController(ConfirmSession(timeout=5.0))
        ctl.close()
        decision = ctl._ask_confirmation(
            Action("send_message", {"text": "hi"}, "test"))
        self.assertFalse(decision)
        self.assertEqual(decision.source, "close")
        self.assertFalse(decision.timed_out)
        self.assertIn("close", decision.reason)
        self.assertIsNone(ctl.snapshot()["pendingConfirm"])

    def test_confirm_timeout_zero_and_nan_sanitized(self):
        s = ConfirmSession(timeout=0)
        ctl = WebUiController(s)
        self.assertEqual(ctl._confirm_timeout_seconds(), 0.0)
        start = time.time()
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(ctl.running)
        self.assertLess(time.time() - start, 1.0)
        self.assertEqual(s.confirmed, [False])

        cases = [
            (float("nan"), 30.0),
            (float("inf"), 30.0),
            (float("-inf"), 30.0),
            (-5.0, 0.0),
            (None, 30.0),
            ("bad", 30.0),
            (0, 0.0),
            (2.5, 2.5),
        ]
        for raw, expected in cases:
            c = WebUiController(ConfirmSession(timeout=raw))
            self.assertEqual(c._confirm_timeout_seconds(), expected, raw)

        # A configured NaN must not crash or time out immediately; it falls
        # back to the 30 s default and can still be approved.
        s3 = ConfirmSession(timeout=float("nan"))
        ctl3 = WebUiController(s3)
        self.assertTrue(ctl3.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl3.snapshot()["pendingConfirm"] is None and time.time() < deadline:
            time.sleep(0.01)
        req = ctl3.snapshot()["pendingConfirm"]
        self.assertEqual(req["timeoutSeconds"], 30.0)
        self.assertTrue(ctl3.confirm(req["id"], True)[0])
        deadline = time.time() + 2
        while ctl3.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s3.confirmed, [True])

    def test_close_joins_worker_and_waits_for_logging(self):
        s = FakeSession()
        ctl = WebUiController(s)
        entered = threading.Event()
        release = threading.Event()
        logged = threading.Event()

        def fake_log(text, result):
            entered.set()
            release.wait(2.0)
            logged.set()

        with mock.patch("openskydive.webui._log_result", side_effect=fake_log):
            self.assertTrue(ctl.submit("work")[0])
            self.assertTrue(entered.wait(2.0))
            closer = threading.Thread(target=ctl.close)
            closer.start()
            time.sleep(0.05)
            self.assertTrue(closer.is_alive())
            self.assertFalse(logged.is_set())
            release.set()
            closer.join(2.0)
        self.assertFalse(closer.is_alive())
        self.assertTrue(logged.is_set())
        self.assertFalse(any(
            t.name == "openskydive-webui-run" and t.is_alive()
            for t in threading.enumerate()))

    def test_close_skips_logging_for_worker_still_running(self):
        s = FakeSession(delay=0.15)
        ctl = WebUiController(s)
        with mock.patch("openskydive.webui._log_result") as log:
            self.assertTrue(ctl.submit("work")[0])
            start = time.time()
            ctl.close()
            elapsed = time.time() - start
        self.assertGreaterEqual(elapsed, 0.12)
        log.assert_not_called()
        self.assertFalse(any(
            t.name == "openskydive-webui-run" and t.is_alive()
            for t in threading.enumerate()))

    def test_snapshot_and_confirm_concurrent_no_deadlock(self):
        s = ConfirmSession(timeout=5.0)
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        req = None
        while time.time() < deadline:
            req = ctl.snapshot()["pendingConfirm"]
            if req is not None:
                break
            time.sleep(0.01)
        self.assertIsNotNone(req)
        errors = []

        def snap_loop():
            try:
                for _ in range(500):
                    ctl.snapshot()
            except Exception as exc:
                errors.append(exc)

        def confirm_once():
            try:
                ok, err = ctl.confirm(req["id"], True)
                if not ok:
                    errors.append(AssertionError(err))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=snap_loop),
                   threading.Thread(target=confirm_once)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(3.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.confirmed, [True])
        ctl.close()

    def test_timeout_marks_denied_risky_event_text(self):
        s = GuardedConfirmSession(timeout=0.1)
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("send hi")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        events = ctl.snapshot()["turns"][0]["events"]
        denied = [e for e in events if e["kind"] == "denied-risky"]
        self.assertTrue(denied)
        self.assertIn("timed out", denied[0]["text"].lower())

    def test_inner_type_error_is_not_replayed_and_legacy_signature_works(self):
        s = InnerTypeErrorSession()
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("do it")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.calls, 1)
        self.assertEqual(s.runs, [("do it", "text")])
        turn = ctl.snapshot()["turns"][0]
        self.assertEqual(turn["status"], "error")
        self.assertIn("inner failure", turn["summary"])

        legacy = LegacySession()
        ctl2 = WebUiController(legacy)
        self.assertTrue(ctl2.submit("legacy")[0])
        deadline = time.time() + 2
        while ctl2.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(legacy.runs, [("legacy", "text")])

    def test_set_mode_is_atomic_with_submit(self):
        s = BlockingModeSession()
        ctl = WebUiController(s)
        mode_result = {}

        def run_mode():
            try:
                mode_result["mode"] = ctl.set_mode("guide")
            except Exception as exc:
                mode_result["error"] = exc

        mt = threading.Thread(target=run_mode)
        mt.start()
        self.assertTrue(s.mode_entered.wait(1.0))
        submit_result = {}

        def run_submit():
            submit_result["value"] = ctl.submit("work")

        st = threading.Thread(target=run_submit)
        st.start()
        time.sleep(0.1)
        # submit() must not have bypassed the in-progress mode change.
        self.assertNotIn("value", submit_result)
        self.assertFalse(ctl.running)
        s.mode_release.set()
        mt.join(2.0)
        st.join(2.0)
        self.assertEqual(mode_result.get("mode"), "guide")
        self.assertTrue(submit_result["value"][0])
        self.assertEqual(s.mode_applied, ["guide"])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)

        # While a turn runs, set_mode refuses before touching the session.
        s2 = BlockingModeSession()
        s2.mode_release.set()
        ctl2 = WebUiController(s2)
        self.assertTrue(ctl2.submit("work")[0])
        with self.assertRaises(ValueError):
            ctl2.set_mode("guide")
        self.assertEqual(s2.mode_applied, [])
        deadline = time.time() + 2
        while ctl2.running and time.time() < deadline:
            time.sleep(0.01)

    def test_snapshot_exposes_ui_state(self):
        s = FakeSession()
        s.listening_active = True
        s.listening_level = 0.4
        ctl = WebUiController(s)
        state = ctl.snapshot()["state"]
        self.assertEqual(state["provider"], "openai-compatible")
        self.assertEqual(state["backend"], "synthetic")
        self.assertTrue(state["listening"])
        self.assertTrue(state["listeningActive"])
        self.assertEqual(state["listeningLevel"], 0.4)
        self.assertEqual(state["speed"], 1.0)


def _post(url, payload=None):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _post_headers(url, payload, headers):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


class TestWebUiServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.static = Path(self.tmp.name)
        (self.static / "assets").mkdir()
        (self.static / "index.html").write_text("<html><body>deck</body></html>")
        (self.static / "assets" / "app.js").write_text("console.log('deck')")
        self.session = FakeSession(delay=0.05)
        self.ctl = WebUiController(self.session)
        self.server = WebUiServer(self.ctl, static_dir=self.static, port=0).start()
        self.url = self.server.url

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def test_static_files_api_snapshot_and_security(self):
        with urllib.request.urlopen(self.url + "/") as resp:
            self.assertIn("deck", resp.read().decode())
            self.assertIn("text/html", resp.headers["Content-Type"])
        with urllib.request.urlopen(self.url + "/assets/app.js") as resp:
            self.assertIn("javascript", resp.headers["Content-Type"])
        snap = json.loads(urllib.request.urlopen(self.url + "/api/snapshot").read().decode())
        self.assertEqual(snap["turns"], [])
        self.assertEqual(snap["state"]["provider"], "openai-compatible")
        try:
            urllib.request.urlopen(self.url + "/../../etc/passwd")
        except urllib.error.HTTPError as exc:
            self.assertIn(exc.code, (403, 404))
        else:
            self.fail("path traversal must be refused")
        try:
            urllib.request.urlopen(self.url + "/api/missing")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)

    def test_run_speed_steer_stop_endpoints(self):
        status, body = _post(self.url + "/api/run", {"instruction": "click at 1,2"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        deadline = time.time() + 2
        while time.time() < deadline:
            snap = json.loads(urllib.request.urlopen(self.url + "/api/snapshot").read())
            if snap["turns"] and snap["turns"][0]["status"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(snap["turns"][0]["status"], "done")
        self.assertEqual(snap["turns"][0]["executed"], ["click x=10 y=20"])

        status, body = _post(self.url + "/api/speed", {"value": "2.5"})
        self.assertEqual(status, 200)
        self.assertEqual(body["speed"], 2.5)
        for bad in ("nan", "NaN", "inf", "-inf", "Infinity",
                    float("nan"), float("inf"), float("-inf")):
            status, body = _post(self.url + "/api/speed", {"value": bad})
            self.assertEqual(status, 400, bad)
            self.assertFalse(body["ok"])
        self.assertEqual(self.session.speeds, [2.5])
        status, body = _post(self.url + "/api/mode", {"mode": "guide"})
        self.assertEqual(status, 200)
        self.assertEqual(body["mode"], "guide")
        self.assertEqual(body["state"]["mode"], "guide")
        status, body = _post(self.url + "/api/mode", {"mode": "nonsense"})
        self.assertEqual(status, 400)
        status, body = _post(self.url + "/api/run", {"instruction": " "})
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])
        status, _ = _post(self.url + "/api/stop")
        self.assertEqual(status, 200)
        self.assertEqual(self.session.stopped, 1)

    def test_http_rejects_csrf_content_type_and_invalid_fields(self):
        status, body = _post_headers(self.url + "/api/run",
                                     {"instruction": "click"},
                                     {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.assertFalse(body["ok"])
        self.assertEqual(self.ctl.snapshot()["turns"], [])
        self.assertFalse(self.ctl.running)

        for payload in (
            {"instruction": None},
            {"instruction": True},
            {"instruction": 5},
            {"instruction": ["click"]},
            {"instruction": ""},
            {},
        ):
            status, body = _post(self.url + "/api/run", payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(body["ok"])
        for payload in ({"text": None}, {"text": 5}, {"text": ""}, {}):
            status, _ = _post(self.url + "/api/steer", payload)
            self.assertEqual(status, 400, payload)
        for payload in ({"mode": None}, {"mode": True}, {"mode": 1}, {"mode": ""}, {}):
            status, _ = _post(self.url + "/api/mode", payload)
            self.assertEqual(status, 400, payload)
        self.assertEqual(self.ctl.snapshot()["turns"], [])
        self.assertFalse(self.ctl.running)

    def test_http_rejects_non_loopback_host_and_cross_origin(self):
        port = self.server.httpd.server_address[1]

        def send(method, path, payload=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            body = json.dumps(payload).encode() if payload is not None else None
            hdrs = {"Content-Type": "application/json"} if body is not None else {}
            hdrs.update(headers or {})
            try:
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                return resp.status, json.loads(raw.decode()) if raw else None
            finally:
                conn.close()

        status, _ = send("GET", "/api/snapshot",
                         headers={"Host": f"evil.example:{port}"})
        self.assertEqual(status, 403)
        status, _ = send("POST", "/api/run", {"instruction": "click"},
                         headers={"Host": f"rebind.example:{port}"})
        self.assertEqual(status, 403)
        status, _ = send("POST", "/api/run", {"instruction": "click"},
                         headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _ = send("POST", "/api/run", {"instruction": "click"},
                         headers={"Origin": f"http://127.0.0.1:{port + 1}"})
        self.assertEqual(status, 403)
        status, _ = send("POST", "/api/run", {"instruction": "click"},
                         headers={"Origin": "null"})
        self.assertEqual(status, 403)
        self.assertEqual(self.ctl.snapshot()["turns"], [])
        self.assertFalse(self.ctl.running)

        status, _ = send("POST", "/api/stop", {},
                         headers={"Origin": f"http://127.0.0.1:{port}"})
        self.assertEqual(status, 200)
        status, _ = send("POST", "/api/stop", {},
                         headers={"Host": f"localhost:{port}",
                                  "Origin": f"http://localhost:{port}"})
        self.assertEqual(status, 200)

    def test_oversized_body_closes_and_malformed_json_no_desync(self):
        port = self.server.httpd.server_address[1]
        raw_sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        try:
            raw_sock.sendall(
                (f"POST /api/run HTTP/1.1\r\n"
                 f"Host: 127.0.0.1:{port}\r\n"
                 f"Content-Type: application/json\r\n"
                 f"Content-Length: {MAX_BODY + 1}\r\n\r\n").encode())
            data = b""
            while True:
                chunk = raw_sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertTrue(data.startswith(b"HTTP/1.1 400"), data[:120])
            self.assertIn(b"Connection: close", data)
            self.assertIn(b"request body too large", data)
        finally:
            raw_sock.close()
        self.assertEqual(self.ctl.snapshot()["turns"], [])

        # Malformed JSON is a 400 and the (fully consumed) body leaves the
        # keep-alive connection usable for the next request.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("POST", "/api/run", body=b"{",
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 400)
            self.assertIn(b"invalid JSON", body)
            conn.request("GET", "/api/snapshot")
            resp2 = conn.getresponse()
            snap = json.loads(resp2.read().decode())
            self.assertEqual(resp2.status, 200)
            self.assertEqual(snap["turns"], [])
        finally:
            conn.close()

    def test_chunked_post_rejected_with_close_no_desync(self):
        port = self.server.httpd.server_address[1]
        raw_sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        data = b""
        try:
            raw_sock.sendall(
                (f"POST /api/run HTTP/1.1\r\n"
                 f"Host: 127.0.0.1:{port}\r\n"
                 f"Content-Type: application/json\r\n"
                 f"Transfer-Encoding: chunked\r\n\r\n"
                 "2\r\n{}\r\n0\r\n\r\n").encode())
            while True:
                try:
                    chunk = raw_sock.recv(4096)
                except ConnectionResetError:
                    break
                if not chunk:
                    break
                data += chunk
        finally:
            raw_sock.close()
        self.assertTrue(data.startswith(b"HTTP/1.1 400"), data[:120])
        self.assertIn(b"Connection: close", data)
        self.assertIn(b"Transfer-Encoding", data)
        # The server closed the connection and did not start a turn.
        self.assertEqual(self.ctl.snapshot()["turns"], [])
        self.assertFalse(self.ctl.running)
        with urllib.request.urlopen(self.url + "/api/snapshot", timeout=3) as resp:
            snap = json.loads(resp.read().decode())
        self.assertEqual(snap["turns"], [])

    def test_server_stop_joins_run_worker(self):
        session = FakeSession(delay=0.2)
        ctl = WebUiController(session)
        srv = WebUiServer(ctl, static_dir=self.static, port=0,
                          start_poller=False).start()
        try:
            self.assertTrue(ctl.submit("work")[0])
            start = time.time()
            srv.stop()
            elapsed = time.time() - start
        finally:
            srv.stop()
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertFalse(ctl.running)
        self.assertFalse(any(
            t.name == "openskydive-webui-run" and t.is_alive()
            for t in threading.enumerate()))

    def test_sse_streams_snapshot_and_live_turn_events(self):
        resp = urllib.request.urlopen(self.url + "/api/events", timeout=5)
        try:
            # Initial snapshot frame
            event, data = self._read_sse(resp)
            self.assertEqual(event, "snapshot")
            self.assertEqual(data["turns"], [])

            ok, _ = self.ctl.submit("click at 3,4")
            self.assertTrue(ok)
            events = []
            deadline = time.time() + 4
            while time.time() < deadline:
                event, data = self._read_sse(resp)
                events.append((event, data))
                if event == "turn_finished":
                    break
            names = [e for e, _ in events]
            self.assertIn("event", names)
            self.assertIn("turn_finished", names)
            finished = next(d for e, d in events if e == "turn_finished")
            self.assertEqual(finished["turn"]["status"], "done")
        finally:
            resp.close()

    @staticmethod
    def _read_sse(resp):
        event = None
        data_lines = []
        while True:
            raw = resp.readline()
            if not raw:
                raise AssertionError("SSE stream closed unexpectedly")
            line = raw.decode().rstrip("\r\n")
            if line == "":
                if data_lines:
                    return event, json.loads("\n".join(data_lines))
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())


class TestWebUiConfirmEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.static = Path(self.tmp.name)
        (self.static / "index.html").write_text("<html><body>deck</body></html>")
        self.session = ConfirmSession(timeout=5.0)
        self.ctl = WebUiController(self.session)
        self.server = WebUiServer(self.ctl, static_dir=self.static, port=0).start()
        self.url = self.server.url

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def _wait_pending(self):
        deadline = time.time() + 2
        while time.time() < deadline:
            pending = self.ctl.snapshot()["pendingConfirm"]
            if pending is not None:
                return pending
            time.sleep(0.01)
        self.fail("no pending confirmation appeared")

    def test_confirm_request_id_and_strict_boolean_validation(self):
        status, _ = _post(self.url + "/api/confirm",
                          {"requestId": "x", "approve": True})
        self.assertEqual(status, 409)

        status, _ = _post(self.url + "/api/run", {"instruction": "send hi"})
        self.assertEqual(status, 200)
        req = self._wait_pending()
        self.assertEqual(req["confirm_id"], req["id"])
        self.assertFalse(re.fullmatch(r"confirm-\d+", req["id"]))
        self.assertEqual(req["source"], "webui")
        self.assertEqual(req["timeout_s"], 5.0)

        for payload in (
            {"approve": True},
            {"requestId": "", "approve": True},
            {"requestId": None, "approve": True},
            {"requestId": 3, "approve": True},
            {"requestId": True, "approve": True},
        ):
            status, body = _post(self.url + "/api/confirm", payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(body["ok"])
        for bad in ("false", "true", 0, 1, None, [], {}):
            status, body = _post(self.url + "/api/confirm",
                                 {"requestId": req["id"], "approve": bad})
            self.assertEqual(status, 400, bad)
        status, _ = _post(self.url + "/api/confirm", {"requestId": req["id"]})
        self.assertEqual(status, 400)
        self.assertIsNotNone(self.ctl.snapshot()["pendingConfirm"])

        status, _ = _post(self.url + "/api/confirm",
                          {"requestId": "wrong-id", "approve": True})
        self.assertEqual(status, 409)
        self.assertIsNotNone(self.ctl.snapshot()["pendingConfirm"])

        status, _ = _post(self.url + "/api/confirm",
                          {"requestId": req["id"], "approve": False})
        self.assertEqual(status, 200)
        status, _ = _post(self.url + "/api/confirm",
                          {"requestId": req["id"], "approve": True})
        self.assertEqual(status, 409)
        deadline = time.time() + 2
        while self.ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.session.confirmed, [False])

    @staticmethod
    def _read_sse(resp):
        event = None
        data_lines = []
        while True:
            raw = resp.readline()
            if not raw:
                raise AssertionError("SSE stream closed unexpectedly")
            line = raw.decode().rstrip("\r\n")
            if line == "":
                if data_lines:
                    return event, json.loads("\n".join(data_lines))
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())

    def test_sse_confirm_request_snapshot_and_resolved_fields(self):
        resp = urllib.request.urlopen(self.url + "/api/events", timeout=5)
        try:
            event, data = self._read_sse(resp)
            self.assertEqual(event, "snapshot")
            self.assertIsNone(data["pendingConfirm"])
            status, _ = _post(self.url + "/api/run",
                              {"instruction": "send hi"})
            self.assertEqual(status, 200)
            deadline = time.time() + 4
            request_frame = None
            while time.time() < deadline:
                name, payload = self._read_sse(resp)
                if name == "confirm_request":
                    request_frame = payload["request"]
                    break
            self.assertIsNotNone(request_frame)
            req_id = request_frame["confirm_id"]
            self.assertEqual(req_id, request_frame["id"])
            self.assertFalse(re.fullmatch(r"confirm-\d+", req_id))
            self.assertEqual(request_frame["kind"], "send_message")
            self.assertIn("send_message", request_frame["action"])
            self.assertTrue(request_frame["reason"])
            self.assertEqual(request_frame["source"], "webui")
            self.assertEqual(request_frame["timeout_s"], 5.0)
            self.assertEqual(request_frame["timeoutSeconds"], 5.0)

            with urllib.request.urlopen(
                    self.url + "/api/snapshot", timeout=3) as snap_resp:
                snap = json.loads(snap_resp.read().decode())
            pending = snap["pendingConfirm"]
            self.assertEqual(pending["confirm_id"], req_id)
            self.assertEqual(pending["source"], "webui")

            status, _ = _post(self.url + "/api/confirm",
                              {"requestId": req_id, "approve": False})
            self.assertEqual(status, 200)
            resolved_frame = None
            while time.time() < deadline:
                name, payload = self._read_sse(resp)
                if name == "confirm_resolved":
                    resolved_frame = payload
                    break
            self.assertIsNotNone(resolved_frame)
            self.assertEqual(resolved_frame["requestId"], req_id)
            self.assertEqual(resolved_frame["confirm_id"], req_id)
            self.assertFalse(resolved_frame["approved"])
            self.assertEqual(resolved_frame["reason"], "denied by user")
            self.assertEqual(resolved_frame["source"], "webui")
            self.assertFalse(resolved_frame["timed_out"])
            self.assertFalse(resolved_frame["timedOut"])
            deadline = time.time() + 2
            while self.ctl.running and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.session.confirmed, [False])
        finally:
            resp.close()


class VerifySession(FakeSession):
    """Session-like fake returning a verification verdict with events."""

    def __init__(self, *, verified=False, reason="effect not observed",
                 stopped_by="unverified"):
        super().__init__()
        self.verified = verified
        self.reason = reason
        self.stopped_by = stopped_by

    def run_instruction(self, text, input_mode="text"):
        self.runs.append((text, input_mode))
        events = [Event("verify", "checking effect")]
        if self.stopped_by:
            events.append(Event("verify-error", "pixel diff too large"))
            events.append(Event("unverified", self.reason))
        else:
            events.append(Event("verify", "done"))
        if callable(self.event_listener):
            for ev in events:
                self.event_listener(ev)
        result = SessionResult(instruction=text,
                               stopped_by=self.stopped_by, events=events)
        # Duck-type the verifier fields until/unless the concurrent
        # session change lands them on SessionResult.
        setattr(result, "verified", self.verified)
        setattr(result, "verification_reason", self.reason)
        return result


class TestWebUiVerification(unittest.TestCase):
    def test_unverified_stopped_turn_status_summary_and_events(self):
        s = VerifySession()
        ctl = WebUiController(s)
        q = ctl.subscribe()
        ok, err = ctl.submit("click the thing")
        self.assertTrue(ok, err)
        deadline = time.time() + 2
        broadcasts = []
        while time.time() < deadline:
            try:
                item = q.get(timeout=0.1)
            except Exception:
                item = None
            if item is not None:
                broadcasts.append(item)
            if not ctl.running and any(
                    b.get("type") == "turn_finished" for b in broadcasts):
                break
        ctl.unsubscribe(q)
        snap = ctl.snapshot()
        turn = snap["turns"][0]
        self.assertEqual(turn["status"], "stopped")
        self.assertEqual(turn["stoppedBy"], "unverified")
        self.assertIn("stopped: unverified", turn["summary"])
        self.assertIn("effect not observed", turn["summary"])
        self.assertEqual(turn["summary"],
                         "Verification failed (0 executed · stopped: unverified: "
                         "effect not observed · verify-error: "
                         "pixel diff too large)")
        self.assertIs(turn.get("verified"), False)
        self.assertEqual(turn.get("verificationReason"), "effect not observed")
        self.assertTrue(turn.get("verificationError"))
        kinds = [e["kind"] for e in turn["events"]]
        self.assertIn("verify", kinds)
        self.assertIn("verify-error", kinds)
        self.assertIn("unverified", kinds)
        event_broadcasts = [b for b in broadcasts
                            if b.get("type") == "event"]
        broadcast_kinds = [b["event"]["kind"] for b in event_broadcasts]
        self.assertIn("verify", broadcast_kinds)
        self.assertIn("verify-error", broadcast_kinds)
        self.assertIn("unverified", broadcast_kinds)
        finished = [b for b in broadcasts
                    if b.get("type") == "turn_finished"]
        self.assertTrue(finished)
        self.assertEqual(finished[-1]["turn"]["status"], "stopped")
        self.assertEqual(finished[-1]["snapshot"]["turns"][0]["stoppedBy"],
                         "unverified")

    def test_unverified_stopped_turn_streams_over_sse(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("<html>ok</html>")
            ctl = WebUiController(VerifySession(reason="no visible change"))
            srv = WebUiServer(ctl, static_dir=static, port=0,
                              start_poller=False).start()
            try:
                resp = urllib.request.urlopen(srv.url + "/api/events",
                                              timeout=5)
                try:
                    def read_event():
                        event, data_lines = None, []
                        while True:
                            raw = resp.readline()
                            if not raw:
                                raise AssertionError("SSE closed badly")
                            line = raw.decode().rstrip("\r\n")
                            if line == "":
                                if data_lines:
                                    return event, json.loads(
                                        "\n".join(data_lines))
                                continue
                            if line.startswith(":"):
                                continue
                            if line.startswith("event:"):
                                event = line.split(":", 1)[1].strip()
                            elif line.startswith("data:"):
                                data_lines.append(
                                    line.split(":", 1)[1].strip())

                    self.assertEqual(read_event()[0], "snapshot")
                    self.assertTrue(ctl.submit("click it")[0])
                    frame_names = []
                    captured = []
                    deadline = time.time() + 4
                    while time.time() < deadline:
                        name, data = read_event()
                        frame_names.append(name)
                        if name == "event":
                            captured.append(data["event"]["kind"])
                        if name == "turn_finished":
                            finished = data
                            break
                    else:
                        self.fail("no turn_finished SSE frame")
                    self.assertIn("event", frame_names)
                    for kind in ("verify", "verify-error", "unverified"):
                        self.assertIn(kind, captured)
                    self.assertEqual(finished["turn"]["status"], "stopped")
                    self.assertEqual(finished["turn"]["stoppedBy"],
                                     "unverified")
                    self.assertIn("no visible change",
                                  finished["turn"]["summary"])
                    self.assertEqual(
                        finished["snapshot"]["turns"][0]["stoppedBy"],
                        "unverified")
                finally:
                    resp.close()
            finally:
                srv.stop()

    def test_verified_true_turn_summary(self):
        s = VerifySession(verified=True, reason="frame matches",
                          stopped_by=None)
        ctl = WebUiController(s)
        self.assertTrue(ctl.submit("click it")[0])
        deadline = time.time() + 2
        while ctl.running and time.time() < deadline:
            time.sleep(0.01)
        turn = ctl.snapshot()["turns"][0]
        self.assertEqual(turn["status"], "done")
        self.assertIsNone(turn["stoppedBy"])
        self.assertEqual(turn["summary"], "Done (0 executed · verified: frame matches)")


class MockSession(FakeSession):
    def __init__(self, allow_mock=False):
        super().__init__()
        self.allow_mock = allow_mock
        self.provider = type("P", (), {"name": "mock"})()


class BlockedResultSession(FakeSession):
    def run_instruction(self, text, input_mode="text"):
        self.runs.append((text, input_mode))
        events = [
            Event("action-failed",
                  "gtk-launch: no such application 'chrome navigate to youtube'",
                  "open_app chrome navigate to youtube"),
            Event("planner-done", "No further actions needed."),
        ]
        if callable(self.event_listener):
            for ev in events:
                self.event_listener(ev)
        return SessionResult(instruction=text, executed=[],
                             blocked=["open_app chrome navigate to youtube"],
                             events=events)


def _clean_config_env(tmpdir):
    return mock.patch.dict(os.environ, {
        "OPENSKYDIVE_CONFIG": str(Path(tmpdir) / "config.json"),
        "OPENSKYDIVE_NO_OPENCODE_AUTH": "1",
    }, clear=False)


class TestWebUiListenAndStatus(unittest.TestCase):
    def test_listen_toggle_controller_and_snapshot_fields(self):
        s = FakeSession()
        ctl = WebUiController(s)
        snap = ctl.snapshot()["state"]
        for key in ("listening", "listeningActive", "listenMode",
                    "speechInput", "speechOutput", "sttBackend",
                    "sttState", "speechInputAvailable", "verifier",
                    "decider", "globalShortcut", "streamPreferred",
                    "reasoningEffort", "isMock", "mockBlocked", "hasApiKey"):
            self.assertIn(key, snap)
        self.assertEqual(snap["listenMode"], "off")
        self.assertTrue(ctl.set_listening(True))
        self.assertTrue(s.listening_active)
        self.assertEqual(s.listening_level, 0.0)
        state = ctl.snapshot()["state"]
        self.assertTrue(state["listening"])
        self.assertTrue(state["listeningActive"])
        self.assertFalse(ctl.set_listening(True) is False)
        self.assertFalse(ctl.set_listening(False))
        self.assertFalse(s.listening_active)
        self.assertIsNone(s.listening_level)
        ctl.close()

    def test_listen_http_toggle_and_strict_validation(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("ok")
            s = FakeSession()
            ctl = WebUiController(s)
            srv = WebUiServer(ctl, static_dir=static, port=0,
                              start_poller=False).start()
            try:
                status, body = _post(srv.url + "/api/listen", {})
                self.assertEqual(status, 200)
                self.assertTrue(body["ok"])
                self.assertTrue(body["listening"])
                self.assertTrue(body["state"]["listeningActive"])
                status, body = _post(srv.url + "/api/listen", {"enabled": False})
                self.assertEqual(status, 200)
                self.assertFalse(body["listening"])
                self.assertFalse(body["state"]["listeningActive"])
                status, body = _post(srv.url + "/api/listen", {"enabled": True})
                self.assertEqual(status, 200)
                self.assertTrue(body["listening"])
                for bad in ({"enabled": "yes"}, {"enabled": 1},
                            {"enabled": None}, {"other": True}):
                    status, body = _post(srv.url + "/api/listen", bad)
                    self.assertEqual(status, 400, bad)
                    self.assertFalse(body["ok"])
                status, body = _post_headers(
                    srv.url + "/api/listen", {},
                    {"Content-Type": "text/plain"})
                self.assertEqual(status, 415)
                port = srv.httpd.server_address[1]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("POST", "/api/listen", body=b"{}", headers={
                        "Content-Type": "application/json",
                        "Origin": "http://evil.example",
                    })
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 403)
                finally:
                    conn.close()
            finally:
                srv.stop()

    def test_listen_unavailable_voice_status_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {
                    "PATH": "",
                    "OPENSKYDIVE_RECORD_STREAM_CMD": "",
                    "OPENSKYDIVE_GUI_STT": "auto",
                    "HEX_BIN": "",
                    "OPENSKYDIVE_NO_OPENCODE_AUTH": "1",
                }, clear=False):
            s = FakeSession()
            ctl = WebUiController(s)
            state = ctl.snapshot()["state"]
            self.assertFalse(state["speechInputAvailable"])
            self.assertIn("unavailable", state["speechInput"].lower())
            self.assertEqual(state["sttState"], "unavailable")
            self.assertTrue(ctl.set_listening(True))
            self.assertTrue(ctl.snapshot()["state"]["listeningActive"])
            ctl.set_listening(False)
            ctl.close()

    def test_repeated_state_polls_do_not_emit_discovery_logs_repeatedly(self):
        import logging
        from openskydive import logging_utils as lu

        with tempfile.TemporaryDirectory() as d, _clean_config_env(d):
            log_state = lu.configure_logging(
                log_dir=Path(d) / "logs",
                console_level=logging.CRITICAL,
                argv=[])
            ctl = WebUiController(FakeSession())
            try:
                env = {
                    "PATH": "",
                    "OPENSKYDIVE_RECORD_STREAM_CMD": "",
                    "OPENSKYDIVE_GUI_STT": "auto",
                    "HEX_BIN": "",
                    "HEX_MODELS_DIR": str(Path(d) / "missing"),
                }
                with mock.patch.dict(os.environ, env, clear=False):
                    ctl.state()
                    for _ in range(25):
                        # Expire controller caches so discovery helpers run
                        # again, as they would on slow TTL boundaries.
                        ctl._invalidate_status_caches(settings=True)
                        ctl.state()
                path = Path(log_state.jsonl_path)
                events = []
                if path.exists():
                    events = [
                        json.loads(line) for line in
                        path.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                names = [event.get("event") for event in events]
                for name in ("hex_discovery", "model_discovery",
                             "availability", "speech_output_resolution",
                             "voice_status"):
                    self.assertLessEqual(names.count(name), 1, name)
            finally:
                ctl.close()
                lu.shutdown_logging()

    def test_state_reflects_settings_changes_with_cached_load(self):
        from openskydive import settings as settings_store

        with tempfile.TemporaryDirectory() as d, _clean_config_env(d):
            ctl = WebUiController(FakeSession())
            try:
                state = ctl.state()
                self.assertTrue(state["stream"])
                self.assertEqual(state["reasoningEffort"], "none")
                settings_store.save_settings({
                    **settings_store.DEFAULT_SETTINGS,
                    "stream": False,
                    "reasoning_effort": "high",
                })
                state = ctl.state()
                self.assertFalse(state["stream"])
                self.assertEqual(state["reasoningEffort"], "high")
            finally:
                ctl.close()

    def test_snapshot_planner_model_verifier_decider_fields(self):
        s = FakeSession()
        s.provider = SimpleNamespace(
            name="planned-hybrid",
            llm=SimpleNamespace(name="openai-compatible",
                                model="deepseek-v4.1-flash"),
            realtime=SimpleNamespace(name="dexter",
                                     server_model="Dexter-1"))
        s.config = SimpleNamespace(
            cursor_speed=1.0, mode="drive",
            verifier=SimpleNamespace(name="heuristic"),
            decider=SimpleNamespace(backend="ollaya:laya:multilingual"))
        with mock.patch.dict(os.environ, {
                "OPENSKYDIVE_NO_OPENCODE_AUTH": "1"}, clear=False):
            ctl = WebUiController(s)
            state = ctl.snapshot()["state"]
        self.assertEqual(state["provider"], "planned-hybrid")
        self.assertIn("deepseek-v4.1-flash", state["model"])
        self.assertIn("Dexter-1", state["model"])
        self.assertEqual(state["verifier"], "heuristic")
        self.assertEqual(state["decider"], "ollaya:laya:multilingual")
        self.assertFalse(state["isMock"])
        self.assertFalse(state["mockBlocked"])
        self.assertTrue(state["speechOutput"])
        ctl.close()

    def test_sse_state_after_listen_toggle_has_listening_fields(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("ok")
            ctl = WebUiController(FakeSession())
            srv = WebUiServer(ctl, static_dir=static, port=0,
                              start_poller=False).start()
            try:
                q = ctl.subscribe()
                self.assertTrue(ctl.set_listening(True))
                msgs = []
                while not q.empty():
                    msgs.append(q.get_nowait())
                state_msgs = [m for m in msgs if m.get("type") == "state"]
                self.assertTrue(state_msgs)
                payload = state_msgs[-1]["state"]
                self.assertTrue(payload["listeningActive"])
                self.assertIn("listenMode", payload)
                self.assertIn("speechInput", payload)
                ctl.unsubscribe(q)
            finally:
                srv.stop()


class TestWebUiMockBlockingAndTurns(unittest.TestCase):
    def test_mock_submit_blocked_no_turn_and_http_409(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("ok")
            with _clean_config_env(d):
                s = MockSession(allow_mock=False)
                ctl = WebUiController(s)
                self.assertTrue(ctl.snapshot()["state"]["isMock"])
                self.assertTrue(ctl.snapshot()["state"]["mockBlocked"])
                ok, err = ctl.submit("Open Chrome and play a video")
                self.assertFalse(ok)
                self.assertIn("Open Settings", err)
                self.assertIn("OpenCode Go", err)
                self.assertEqual(ctl.snapshot()["turns"], [])
                self.assertEqual(s.runs, [])
                self.assertFalse(ctl.running)
                srv = WebUiServer(ctl, static_dir=static, port=0,
                                  start_poller=False).start()
                try:
                    status, body = _post(
                        srv.url + "/api/run",
                        {"instruction": "Open Chrome and play a video"})
                    self.assertEqual(status, 409)
                    self.assertFalse(body["ok"])
                    self.assertIn("Open Settings", body["error"])
                    self.assertEqual(ctl.snapshot()["turns"], [])
                finally:
                    srv.stop()

    def test_mock_explicit_allow_runs_marked_demo_not_verified(self):
        with _clean_config_env(tempfile.gettempdir()):
            s = MockSession(allow_mock=True)
            ctl = WebUiController(s)
            self.assertFalse(ctl.snapshot()["state"]["mockBlocked"])
            ok, err = ctl.submit("click at 10,20")
            self.assertTrue(ok, err)
            deadline = time.time() + 2
            while ctl.running and time.time() < deadline:
                time.sleep(0.01)
            turn = ctl.snapshot()["turns"][0]
            self.assertEqual(turn["status"], "blocked")
            self.assertTrue(turn["demo"])
            self.assertIn("Demo/mock planner — not verified", turn["summary"])
            self.assertNotIn("Done", turn["summary"])
            self.assertIn("Simulated", turn["summary"])
            ctl.close()
        with _clean_config_env(tempfile.gettempdir()):
            with mock.patch.dict(os.environ, {"OPENSKYDIVE_ALLOW_MOCK": "1"}):
                s2 = MockSession(allow_mock=False)
                ctl2 = WebUiController(s2)
                self.assertFalse(ctl2.snapshot()["state"]["mockBlocked"])
                self.assertTrue(ctl2.submit("click at 10,20")[0])
                deadline = time.time() + 2
                while ctl2.running and time.time() < deadline:
                    time.sleep(0.01)
                ctl2.close()

    def test_failed_action_with_zero_executed_is_not_done(self):
        with tempfile.TemporaryDirectory() as d:
            with _clean_config_env(d):
                s = BlockedResultSession()
                ctl = WebUiController(s)
                ok, err = ctl.submit("Open Chrome, play a YouTube video")
                self.assertTrue(ok, err)
                deadline = time.time() + 2
                while ctl.running and time.time() < deadline:
                    time.sleep(0.01)
                turn = ctl.snapshot()["turns"][0]
                self.assertEqual(turn["status"], "blocked")
                self.assertFalse(turn["demo"])
                self.assertTrue(turn["summary"].startswith("Blocked ("))
                self.assertNotIn("Done", turn["summary"])
                self.assertIn("1 blocked", turn["summary"])
                self.assertIn("action-failed", turn["summary"])
                kinds = [e["kind"] for e in turn["events"]]
                self.assertIn("action-failed", kinds)
                ctl.close()


class TestWebUiSettingsApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.static = Path(self.tmp.name) / "static"
        self.static.mkdir()
        (self.static / "index.html").write_text("ok")
        self.env_patch = _clean_config_env(self.tmp.name)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.session = FakeSession()
        self.ctl = WebUiController(self.session)
        self.server = WebUiServer(self.ctl, static_dir=self.static,
                                  port=0, start_poller=False).start()
        self.url = self.server.url

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def test_get_settings_safe_defaults(self):
        status, _ = 200, None
        with urllib.request.urlopen(self.url + "/api/settings",
                                    timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode())
        self.assertEqual(data["backend"], "auto")
        self.assertEqual(data["provider_preset"], "opencode-go")
        self.assertEqual(data["base_url"], "https://opencode.ai/zen/go/v1")
        self.assertEqual(data["model"], "deepseek-v4.1-flash")
        self.assertEqual(data["reasoning_effort"], "none")
        self.assertIs(data["stream"], True)
        self.assertFalse(data["hasApiKey"])
        self.assertNotIn("api_key", data)
        self.assertIn("opencode-go", data["options"]["providerPresets"])

    def test_post_settings_validation_and_live_apply_without_key_leak(self):
        secret = "sk-live-settings-secret-123456789"
        status, body = _post(self.url + "/api/settings",
                             {"unknown": "x"})
        self.assertEqual(status, 400)
        status, body = _post(self.url + "/api/settings",
                             {"stream": "yes"})
        self.assertEqual(status, 400)
        status, body = _post(self.url + "/api/settings",
                             {"base_url": "ftp://bad"})
        self.assertEqual(status, 400)
        status, body = _post_headers(
            self.url + "/api/settings",
            {"backend": "mock"}, {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

        status, body = _post(self.url + "/api/settings", {
            "backend": "openai-compatible",
            "provider_preset": "opencode-go",
            "base_url": "https://api.example.com/v1",
            "api_key": secret,
            "model": "deepseek-v4.1-flash",
            "reasoning_effort": "none",
            "stream": True,
            "verifier": "heuristic",
            "decider": "local",
        })
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        dumped = json.dumps(body)
        self.assertNotIn(secret, dumped)
        self.assertNotIn("sk-live", dumped)
        self.assertTrue(body["settings"]["hasApiKey"])
        self.assertEqual(body["settings"]["apiKeySource"], "saved")
        self.assertEqual(body["state"]["provider"], "openai-compatible")
        self.assertEqual(body["state"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(body["state"]["verifier"], "heuristic")
        self.assertEqual(body["state"]["decider"], "local")
        self.assertEqual(body["state"]["reasoningEffort"], "none")
        self.assertTrue(body["state"]["streamPreferred"])
        self.assertEqual(self.session.provider.name, "openai-compatible")
        self.assertEqual(self.session.provider.model, "deepseek-v4.1-flash")
        self.assertEqual(self.session.config.verifier.name, "heuristic")
        self.assertEqual(self.session.config.decider.name, "local")

        with urllib.request.urlopen(self.url + "/api/settings",
                                    timeout=3) as resp:
            raw = resp.read().decode()
        self.assertNotIn(secret, raw)
        data = json.loads(raw)
        self.assertTrue(data["hasApiKey"])
        self.assertNotIn("api_key", data)

        with urllib.request.urlopen(self.url + "/api/snapshot",
                                    timeout=3) as resp:
            snap_raw = resp.read().decode()
        self.assertNotIn(secret, snap_raw)
        snap = json.loads(snap_raw)
        self.assertEqual(snap["state"]["provider"], "openai-compatible")
        self.assertEqual(snap["state"]["model"], "deepseek-v4.1-flash")
        self.assertTrue(snap["state"]["hasApiKey"])

        cfg_path = Path(os.environ["OPENSKYDIVE_CONFIG"])
        self.assertTrue(cfg_path.is_file())
        self.assertEqual(cfg_path.stat().st_mode & 0o077, 0)
        stored = json.loads(cfg_path.read_text())
        self.assertEqual(stored["api_key"], secret)

        # After applying a real provider, submit works.
        status, body = _post(self.url + "/api/run",
                             {"instruction": "click at 1,2"})
        self.assertEqual(status, 200, body)
        deadline = time.time() + 2
        while self.ctl.running and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.ctl.snapshot()["turns"][0]["status"], "done")

    def test_post_settings_ollaya_verifier_model_applies_and_persists(self):
        from openskydive import settings as settings_store
        status, body = _post(self.url + "/api/settings", {
            "backend": "auto",
            "provider_preset": "opencode-go",
            "base_url": "https://opencode.ai/zen/go/v1",
            "model": "deepseek-v4.1-flash",
            "reasoning_effort": "none",
            "stream": True,
            "dexter_url": "ws://127.0.0.1:19999/ws",
            "verifier": "ollaya",
            "verifier_model": "d1:3b-vision",
            "decider": "off",
            "decider_model": "",
            "stt": "auto",
            "allow_mock": False,
        })
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["settings"]["verifier"], "ollaya")
        self.assertEqual(body["settings"]["verifier_model"], "d1:3b-vision")
        self.assertEqual(body["state"]["verifier"], "ollaya:d1:3b-vision")
        verifier = self.session.config.verifier
        self.assertIsNotNone(verifier)
        self.assertEqual(getattr(verifier, "backend", None),
                         "ollaya:d1:3b-vision")
        stored = settings_store.load_settings()
        self.assertEqual(stored["verifier"], "ollaya")
        self.assertEqual(stored["verifier_model"], "d1:3b-vision")

    def test_post_settings_rejected_while_running(self):
        slow = FakeSession(delay=0.3)
        ctl = WebUiController(slow)
        srv = WebUiServer(ctl, static_dir=self.static, port=0,
                          start_poller=False).start()
        try:
            self.assertTrue(ctl.submit("work")[0])
            status, body = _post(srv.url + "/api/settings",
                                 {"backend": "mock"})
            self.assertEqual(status, 409)
            self.assertIn("running", body["error"].lower())
            self.assertTrue(ctl.running)
        finally:
            srv.stop()

    def test_models_endpoint_uses_server_side_key_and_fallback(self):
        captured = {}

        def fake_fetch(base_url, api_key="", *, timeout=6.0, transport=None):
            captured["base"] = base_url
            captured["key"] = api_key
            return ["deepseek-v4.1-flash", "gpt-6-luna"]

        with mock.patch("openskydive.settings.fetch_models",
                        side_effect=fake_fetch):
            status, body = _post(self.url + "/api/models", {
                "base_url": "https://opencode.ai/zen/go/v1",
                "api_key": "sk-entered-secret-123456",
            })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["models"],
                         ["deepseek-v4.1-flash", "gpt-6-luna"])
        self.assertFalse(body["fallback"])
        self.assertEqual(body["defaultModel"], "deepseek-v4.1-flash")
        self.assertEqual(captured["key"], "sk-entered-secret-123456")
        self.assertNotIn("sk-entered-secret", json.dumps(body))

        def boom(base_url, api_key="", *, timeout=6.0, transport=None):
            raise ValueError("upstream 401 for sk-entered-secret-123456")

        with mock.patch("openskydive.settings.fetch_models", side_effect=boom):
            status, body = _post(self.url + "/api/models", {
                "base_url": "https://opencode.ai/zen/go/v1",
                "api_key": "sk-entered-secret-123456",
            })
        self.assertEqual(status, 200, body)
        self.assertTrue(body["fallback"])
        self.assertIn("deepseek-v4.1-flash", body["models"])
        self.assertIsNotNone(body["error"])
        self.assertNotIn("sk-entered-secret", json.dumps(body))

        status, body = _post(self.url + "/api/models",
                             {"base_url": 5})
        self.assertEqual(status, 400)
        status, body = _post_headers(
            self.url + "/api/models", {"base_url": "https://x.example"},
            {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_dexter_test_endpoint(self):
        with mock.patch("openskydive.server_lifecycle.port_ready",
                        return_value=True):
            status, body = _post(self.url + "/api/dexter/test",
                                 {"url": "ws://127.0.0.1:8765/ws"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["reachable"])
        status, body = _post(self.url + "/api/dexter/test",
                             {"url": "ws://10.0.0.5:8765/ws"})
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertFalse(body["reachable"])
        status, body = _post(self.url + "/api/dexter/test", {"url": 123})
        self.assertEqual(status, 400)


class TestRunWebGui(unittest.TestCase):
    def test_missing_assets_is_clear_error(self):
        from openskydive.frames import BackendUnavailable

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(BackendUnavailable) as cm:
                run_web_gui(FakeSession(), open_browser=False, static_dir=d)
            self.assertIn("assets", str(cm.exception).lower())
            self.assertFalse(web_assets_ready(Path(d)))

    def test_open_browser_false_returns_started_server(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("ok")
            srv = run_web_gui(FakeSession(), open_browser=False, static_dir=static, port=0)
            try:
                self.assertTrue(srv.url.startswith("http://127.0.0.1:"))
                self.assertTrue(web_assets_ready(static))
                self.assertIsNotNone(srv.controller.voice_listener)
                self.assertIsNotNone(srv.voice_listener)
                with urllib.request.urlopen(srv.url + "/api/snapshot", timeout=3) as r:
                    self.assertIn(b"state", r.read())
            finally:
                srv.stop()

    def test_listen_mode_starts_global_shortcut_watcher(self):
        with tempfile.TemporaryDirectory() as d:
            static = Path(d)
            (static / "index.html").write_text("ok")
            session = FakeSession()
            watcher = mock.Mock()
            with mock.patch("openskydive.webui.start_listen_shortcut",
                            return_value=(watcher, "active", None)) as start:
                srv = run_web_gui(session, listen_mode="ptt",
                                  open_browser=False, static_dir=static,
                                  port=0)
                try:
                    start.assert_called_once_with(session, mode="ptt")
                    self.assertEqual(srv.controller.listen_mode, "ptt")
                    self.assertEqual(srv.controller.global_shortcut, "active")
                    self.assertIs(srv.listen_watcher, watcher)
                    state = srv.controller.snapshot()["state"]
                    self.assertEqual(state["globalShortcut"], "active")
                    self.assertTrue(state["globalShortcutAvailable"])
                    self.assertEqual(state["listenMode"], "ptt")
                finally:
                    srv.stop()
            watcher.stop_watching.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
