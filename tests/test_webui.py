import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from types import SimpleNamespace

from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.session import AgentSession, Event, SessionConfig, SessionResult
from openskydive.webui import (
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
        self.provider = type("P", (), {"name": "mock"})()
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
        self.assertEqual(ctl2.snapshot()["turns"][0]["status"], "done")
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

    def test_snapshot_exposes_ui_state(self):
        s = FakeSession()
        s.listening_active = True
        s.listening_level = 0.4
        ctl = WebUiController(s)
        state = ctl.snapshot()["state"]
        self.assertEqual(state["provider"], "mock")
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
        self.assertEqual(snap["state"]["provider"], "mock")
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
                with urllib.request.urlopen(srv.url + "/api/snapshot", timeout=3) as r:
                    self.assertIn(b"state", r.read())
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
