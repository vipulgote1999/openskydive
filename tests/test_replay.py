import json
import os
import tempfile
import unittest

from openskydive.cli import _write_events_json
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.replay import (
    format_replay, group_instructions, load_records, replay_events,
)
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig


def _record(path):
    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))
    result = session.run_instruction("click at 42,77")
    _write_events_json(path, [result])
    return result


class TestReplay(unittest.TestCase):
    def test_replay_matches_recording(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _record(path)
            records = load_records(path)
            self.assertEqual(records[0]["result_index"], 0)
            executed = [r for r in records if r["kind"] == "executed"]
            self.assertEqual(executed[0]["action_args"], {"x": 42, "y": 77})
            results = replay_events(path)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["matched"], results)
            self.assertIn("ALL MATCHED: True", format_replay(results))

    def test_replay_detects_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _record(path)
            records = load_records(path)
            for rec in records:
                if rec["kind"] == "executed":
                    rec["action"] = "click x=1 y=1"
                    break
            with open(path, "w") as fh:
                for rec in records:
                    fh.write(json.dumps(rec) + "\n")
            results = replay_events(path)
            self.assertFalse(results[0]["matched"])

    def test_group_instructions_fallback_contiguous(self):
        records = [
            {"kind": "executed", "action": "click x=1 y=2",
             "instruction": "click", "input_mode": "text"},
            {"kind": "executed", "action": "click x=3 y=4",
             "instruction": "click", "input_mode": "text"},
            {"kind": "executed", "action": "type text='hi'",
             "instruction": "type hi", "input_mode": "voice"},
        ]
        groups = group_instructions(records)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["actions"],
                         ["click x=1 y=2", "click x=3 y=4"])


    def test_replay_matches_denied_recording(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            session = AgentSession(
                SyntheticFrameSource(320, 200), SyntheticInputBackend(),
                MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, frame_wait_timeout=0.05))
            result = session.run_instruction("send message: hello")
            self.assertTrue(result.denied)
            _write_events_json(path, [result])
            results = replay_events(path)
            self.assertTrue(results[0]["matched"], results)
            self.assertTrue(results[0]["denied"])


    def test_replay_detects_structured_args_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _record(path)
            records = load_records(path)
            for rec in records:
                if rec["kind"] == "executed":
                    rec["action_args"] = {"x": 1, "y": 1}
                    break
            with open(path, "w") as fh:
                for rec in records:
                    fh.write(json.dumps(rec) + "\n")
            results = replay_events(path)
            self.assertFalse(results[0]["matched"], results)


    def test_replay_detects_denied_args_tamper(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            session = AgentSession(
                SyntheticFrameSource(320, 200), SyntheticInputBackend(),
                MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, frame_wait_timeout=0.05))
            result = session.run_instruction("send message: hello")
            self.assertTrue(result.denied)
            _write_events_json(path, [result])
            records = load_records(path)
            for rec in records:
                if rec["kind"] == "denied-risky":
                    rec["action_args"] = {"text": "tampered"}
                    break
            with open(path, "w") as fh:
                for rec in records:
                    fh.write(json.dumps(rec) + "\n")
            results = replay_events(path)
            self.assertFalse(results[0]["matched"], results)


if __name__ == "__main__":
    unittest.main()
