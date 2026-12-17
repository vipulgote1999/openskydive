import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from openskydive.actions import Action
from openskydive.routines import (
    RoutineError, RoutineReplayProvider, Routines, sanitize_steps,
)


CALC_STEPS = [
    Action("open_app", {"app": "Calculator"}),
    Action("wait", {"seconds": 1}),
    Action("key", {"keys": ["Escape"]}),
    Action("type", {"text": "8*8"}),
    Action("key", {"keys": ["Return"]}),
    Action("wait", {"seconds": 1}),
]


class TestRoutinesStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Routines(Path(self.tmp.name) / "routines.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_get_list_delete_persist_owner_only(self):
        saved = self.store.save("calc8", CALC_STEPS,
                                request="Calculate 8 times 8", verified=True)
        self.assertEqual(saved["name"], "calc8")
        self.assertEqual(len(saved["steps"]), len(CALC_STEPS))
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        got = self.store.get("CALC8")
        self.assertEqual(got["request"], "Calculate 8 times 8")
        self.assertEqual([s["kind"] for s in got["steps"]],
                         ["open_app", "wait", "key", "type", "key", "wait"])
        self.assertEqual([r["name"] for r in self.store.list()], ["calc8"])
        actions = self.store.replay_actions("calc8")
        self.assertEqual(actions[3].args["text"], "8*8")
        self.assertEqual(actions[0].source, "routine:calc8")
        # reload
        again = Routines(self.store.path)
        self.assertIsNotNone(again.get("calc8"))
        again.record_use("calc8")
        self.assertEqual(Routines(self.store.path).get("calc8")["uses"], 1)
        self.assertTrue(self.store.delete("calc8"))
        self.assertIsNone(self.store.get("calc8"))
        self.assertFalse(self.store.delete("calc8"))

    def test_refuses_unverified_unsafe_secret_and_bad_names(self):
        with self.assertRaises(RoutineError):
            self.store.save("x", CALC_STEPS, verified=False)
        with self.assertRaises(RoutineError):
            self.store.save("x", [{"kind": "click", "args": {"x": 1, "y": 2}}],
                            verified=True)
        with self.assertRaises(RoutineError):
            self.store.save("x", [{"kind": "send_message", "args": {"text": "hi"}}],
                            verified=True)
        with self.assertRaises(RoutineError):
            self.store.save("x", [
                {"kind": "type", "args": {"text": "sudo rm -rf /tmp/x"}}
            ], verified=True)
        with self.assertRaises(RoutineError):
            self.store.save("x", [
                {"kind": "type", "args": {"text": "sk-proj-abcdefgh12345678"}}
            ], verified=True)
        with self.assertRaises(RoutineError):
            self.store.save("x", CALC_STEPS, verified=True,
                            request="use token sk-proj-abcdefgh12345678")
        with self.assertRaises(RoutineError):
            self.store.save("bad name!", CALC_STEPS, verified=True)
        with self.assertRaises(RoutineError):
            sanitize_steps([])
        with self.assertRaises(RoutineError):
            sanitize_steps([{"kind": "wait", "args": {"seconds": 1}}] * 41)

    def test_corrupt_file_is_safe(self):
        self.store.path.write_text("{broken")
        self.assertIsNone(self.store.get("x"))
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(RoutineError):
            self.store.save("x", CALC_STEPS, verified=True)


class _Inner:
    name = "inner"
    def __init__(self):
        self.calls = 0
        self.cleared = 0
    def plan(self, instruction, frame, history):
        self.calls += 1
        return [Action("wait", {"seconds": 0})]
    def plan_stream(self, instruction, frames, history):
        return self.plan(instruction, frames[-1] if frames else None, history)
    def clear_caches(self):
        self.cleared += 1


class TestRoutineReplayProvider(unittest.TestCase):
    def test_replays_one_by_one_then_delegates_and_resets(self):
        inner = _Inner()
        prov = RoutineReplayProvider(inner, "calc8", CALC_STEPS)
        got = [prov.plan("anything", None, []) for _ in range(len(CALC_STEPS) + 2)]
        self.assertEqual([[a.kind for a in g] for g in got[:len(CALC_STEPS)]],
                         [[s.kind] for s in CALC_STEPS])
        self.assertEqual(got[len(CALC_STEPS)], [])
        self.assertEqual(got[len(CALC_STEPS) + 1][0].kind, "wait")  # delegated
        self.assertEqual(inner.calls, 1)
        prov.clear_caches()
        self.assertEqual(inner.cleared, 1)
        self.assertEqual(prov.plan("anything", None, [])[0].kind, "open_app")
        # plan_stream also replays when pending
        self.assertEqual(prov.plan_stream("x", [], [])[0].kind, "wait")


class _VerifyTrue:
    name = "vt"
    def verify(self, instruction, frame=None, history=None,
               result_events=None, attempts=1):
        from openskydive.verify import VerificationResult
        return VerificationResult(verified=True, reason="ok", confidence=1.0)


class _OneWait:
    name = "onewait"
    def __init__(self):
        self.calls = 0
    def plan(self, instruction, frame, history):
        self.calls += 1
        return [Action("wait", {"seconds": 0}, "p")] if self.calls == 1 else []


class TestRoutineSessionIntegration(unittest.TestCase):
    def test_verified_task_saves_routine_successfully(self):
        from openskydive.frames import SyntheticFrameSource
        from openskydive.input_backends import SyntheticInputBackend
        from openskydive.overlay import HeadlessOverlay
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        with tempfile.TemporaryDirectory() as d:
            store = Routines(Path(d) / "routines.json")
            session = AgentSession(
                SyntheticFrameSource(160, 120), SyntheticInputBackend(),
                _OneWait(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, first_frame_timeout=2.0,
                                     instant_commands=False,
                                     verifier=_VerifyTrue()))
            session.routine_store = store
            session.routine_save_name = "wait-one"
            result = session.run_instruction("wait a moment")
            self.assertTrue(result.verified)
            self.assertEqual(session.saved_routines, ["wait-one"])
            self.assertTrue(any(e.kind == "routine" and "saved routine" in e.text
                                for e in result.events))
            self.assertIsNotNone(store.get("wait-one"))


if __name__ == "__main__":
    unittest.main()
