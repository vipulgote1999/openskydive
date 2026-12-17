import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import warnings

from openskydive.cli import _write_events_json
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.replay import (
    ReplayError, format_replay, group_instructions, load_records,
    replay_events,
)
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "scripts", "replay_events.py")


def _new_session():
    return AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))


def _record(path):
    session = _new_session()
    result = session.run_instruction("click at 42,77")
    _write_events_json(path, [result])
    return result


def _write_records(path, records) -> None:
    with open(path, "w") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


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


    def test_malformed_json_reports_path_and_line(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            first = {"kind": "executed", "action": "click x=1 y=2",
                     "instruction": "click", "input_mode": "text"}
            with open(path, "w") as fh:
                fh.write(json.dumps(first) + "\n")
                fh.write('{"kind": "executed", broken\n')
                fh.write(json.dumps(first) + "\n")
            with self.assertRaises(ReplayError) as ctx:
                load_records(path)
            err = ctx.exception
            self.assertIsInstance(err, ValueError)
            self.assertEqual(err.path, path)
            self.assertEqual(err.line, 2)
            self.assertIn(f"{path}:2:", str(err))
            self.assertIn("invalid JSON", str(err))
            self.assertEqual(err.prior_records, [first])


    def test_invalid_field_types_are_rejected(self):
        cases = [
            ("instruction list",
             {"kind": "executed", "action": "click", "instruction": ["click"]},
             "instruction"),
            ("action integer",
             {"kind": "executed", "action": 5}, "action"),
            ("kind list",
             {"kind": ["executed"]}, "kind"),
            ("text object",
             {"kind": "executed", "text": {"a": 1}}, "text"),
            ("input_mode bool",
             {"kind": "executed", "input_mode": True}, "input_mode"),
            ("result_index bool",
             {"kind": "executed", "result_index": True}, "result_index"),
            ("result_index negative",
             {"kind": "executed", "result_index": -1}, "result_index"),
            ("result_index string",
             {"kind": "executed", "result_index": "0"}, "result_index"),
            ("ts nan",
             {"kind": "executed", "ts": float("nan")}, "ts"),
            ("ts infinity",
             {"kind": "executed", "ts": float("inf")}, "ts"),
            ("ts string",
             {"kind": "executed", "ts": "123"}, "ts"),
            ("ts bool",
             {"kind": "executed", "ts": False}, "ts"),
            ("action_args list",
             {"kind": "executed", "action": "click",
              "action_args": [1, 2]}, "action_args"),
            ("action_args string",
             {"kind": "executed", "action": "click",
              "action_args": "bad"}, "action_args"),
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            for name, record, field in cases:
                with self.subTest(name=name):
                    _write_records(path, [record])
                    with self.assertRaises(ReplayError) as ctx:
                        load_records(path)
                    err = ctx.exception
                    self.assertEqual(err.line, 1)
                    self.assertIn(f"{path}:1:", str(err))
                    self.assertIn(field, str(err))
            with self.subTest(name="non-object JSON"):
                with open(path, "w") as fh:
                    fh.write("[1, 2]\n")
                with self.assertRaises(ReplayError) as ctx:
                    load_records(path)
                self.assertEqual(ctx.exception.line, 1)
                self.assertIn("JSON object", str(ctx.exception))


    def test_unknown_kind_and_omitted_fields_accepted(self):
        records = [
            {"kind": "future-event", "text": "hello",
             "instruction": "click at 1,2", "result_index": 0},
            {"kind": "executed", "action": "click x=1 y=2",
             "instruction": "click at 1,2", "result_index": 0},
            {},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _write_records(path, records)
            loaded = load_records(path)
            self.assertEqual(loaded, records)
            groups = group_instructions(loaded[:2])
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["actions"], ["click x=1 y=2"])
            self.assertEqual(groups[0]["input_mode"], "text")


    def test_trailing_truncated_record_preserves_prior_results(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _record(path)
            valid_count = len(load_records(path))
            with open(path, "a") as fh:
                fh.write('{"kind": "executed", "action": "click x=1 y=2"\n')
            with self.assertRaises(ReplayError) as ctx:
                load_records(path)
            self.assertEqual(ctx.exception.line, valid_count + 1)
            self.assertEqual(len(ctx.exception.prior_records), valid_count)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                partial = load_records(path, partial=True)
            self.assertEqual(len(partial), valid_count)
            self.assertTrue(any("truncated" in str(w.message)
                                for w in caught))
            with warnings.catch_warnings(record=True):
                warnings.simplefilter("always")
                results = replay_events(path)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["matched"], results)
            self.assertIn("ALL MATCHED: True", format_replay(results))


    def test_malformed_non_trailing_record_still_errors(self):
        line = json.dumps({
            "kind": "executed", "action": "click x=42 y=77",
            "instruction": "click at 42,77", "input_mode": "text",
            "result_index": 0})
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            with open(path, "w") as fh:
                fh.write(line + "\n{not json\n" + line + "\n")
            with self.assertRaises(ReplayError) as ctx:
                replay_events(path)
            self.assertEqual(ctx.exception.line, 2)
            with self.assertRaises(ReplayError) as ctx:
                load_records(path, partial=True)
            self.assertEqual(ctx.exception.line, 2)


    def test_missing_and_inaccessible_path_errors(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.jsonl")
            with self.assertRaises(ReplayError) as ctx:
                load_records(missing)
            self.assertIn("not found", str(ctx.exception))
            self.assertIn(missing, str(ctx.exception))
            with self.assertRaises(ReplayError):
                replay_events(missing)
            with self.assertRaises(ReplayError) as ctx:
                load_records(d)
            self.assertIn("directory", str(ctx.exception))
            path = os.path.join(d, "secret.jsonl")
            _write_records(path, [{"kind": "instruction", "text": "hi"}])
            os.chmod(path, 0)
            try:
                if os.geteuid() != 0:
                    with self.assertRaises(ReplayError) as ctx:
                        load_records(path)
                    self.assertIn("permission", str(ctx.exception))
            finally:
                os.chmod(path, 0o600)


    def test_non_regular_paths_rejected_without_blocking(self):
        with tempfile.TemporaryDirectory() as d:
            fifo = os.path.join(d, "events.fifo")
            os.mkfifo(fifo)
            started = time.monotonic()
            with self.assertRaises(ReplayError) as ctx:
                load_records(fifo)
            self.assertLess(time.monotonic() - started, 2.0)
            err = ctx.exception
            self.assertEqual(err.path, fifo)
            self.assertIn("not a regular file", str(err))
            self.assertIn(fifo, str(err))
            with self.assertRaises(ReplayError) as ctx:
                replay_events(fifo)
            self.assertEqual(ctx.exception.path, fifo)
            self.assertIn("not a regular file", str(ctx.exception))
            r = subprocess.run(
                [sys.executable, SCRIPT, fifo],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 2)
            self.assertIn(fifo, r.stderr)
            self.assertIn("not a regular file", r.stderr)

            zero = "/dev/zero"
            if os.path.exists(zero):
                started = time.monotonic()
                with self.assertRaises(ReplayError) as ctx:
                    load_records(zero)
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(ctx.exception.path, zero)
                self.assertIn("not a regular file", str(ctx.exception))

            directory = os.path.join(d, "dir.jsonl")
            os.mkdir(directory)
            with self.assertRaises(ReplayError) as ctx:
                load_records(directory)
            self.assertEqual(ctx.exception.path, directory)
            self.assertIn("directory", str(ctx.exception))

    def test_instant_commands_replay_and_detect_mismatch(self):
        session = _new_session()
        results_in = [session.run_instruction("scroll down 2"),
                      session.run_instruction("next tab")]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _write_events_json(path, results_in)
            records = load_records(path)
            instant = [r for r in records if r.get("kind") == "instant"]
            self.assertEqual(len(instant), 2)
            self.assertIn("executed", [r.get("kind") for r in records])
            results = replay_events(path)
            self.assertEqual([r["instruction"] for r in results],
                             ["scroll down 2", "next tab"])
            self.assertTrue(all(r["matched"] for r in results), results)
            self.assertIn("ALL MATCHED: True", format_replay(results))
            for rec in records:
                if (rec.get("kind") == "executed"
                        and rec.get("instruction") == "scroll down 2"):
                    rec["action_args"] = {"direction": "up", "amount": 2}
                    break
            _write_records(path, records)
            results = replay_events(path)
            self.assertFalse(results[0]["matched"], results)
            self.assertTrue(results[1]["matched"], results)
            self.assertIn("ALL MATCHED: False", format_replay(results))


    def test_replay_script_reports_errors_to_stderr_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.jsonl")
            r = subprocess.run(
                [sys.executable, SCRIPT, missing],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2)
            self.assertIn(missing, r.stderr)
            self.assertIn("not found", r.stderr)
            bad = os.path.join(d, "bad.jsonl")
            with open(bad, "w") as fh:
                fh.write('{"kind": "executed", broken\n')
            r = subprocess.run(
                [sys.executable, SCRIPT, bad],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2)
            self.assertIn(f"{bad}:1:", r.stderr)
            self.assertIn("invalid JSON", r.stderr)


    def test_replay_preserves_stateful_instant_again_repeat(self):
        session = _new_session()
        results_in = [session.run_instruction("scroll down 2"),
                      session.run_instruction("again")]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            _write_events_json(path, results_in)
            results = replay_events(path)
            self.assertEqual([r["instruction"] for r in results],
                             ["scroll down 2", "again"])
            self.assertTrue(all(r["matched"] for r in results), results)
            self.assertEqual(results[1]["replayed"],
                             ["scroll amount=2 direction='down'"])
            records = load_records(path)
            for rec in records:
                if (rec.get("kind") == "executed"
                        and rec.get("instruction") == "again"):
                    rec["action_args"] = {"direction": "down", "amount": 3}
                    break
            _write_records(path, records)
            results = replay_events(path)
            self.assertTrue(results[0]["matched"], results)
            self.assertFalse(results[1]["matched"], results)


    def test_empty_or_blank_recording_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            for name, content in (("empty.jsonl", ""),
                                  ("blank.jsonl", "\n   \n\t\n")):
                with self.subTest(name=name):
                    path = os.path.join(d, name)
                    with open(path, "w") as fh:
                        fh.write(content)
                    self.assertEqual(load_records(path), [])
                    with self.assertRaises(ReplayError) as ctx:
                        replay_events(path)
                    self.assertEqual(ctx.exception.path, path)
                    self.assertIn("no records", str(ctx.exception))
                    r = subprocess.run(
                        [sys.executable, SCRIPT, path],
                        capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 2)
                    self.assertEqual(r.stdout, "")
                    self.assertIn("no records", r.stderr)
                    self.assertIn(path, r.stderr)
        self.assertIn("ALL MATCHED: False", format_replay([]))


    def test_nested_non_finite_action_args_rejected(self):
        bad_values = [
            {"x": [1, {"y": float("nan")}]},
            {"deep": {"list": [float("inf")]}},
            {"x": float("-inf")},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            for idx, value in enumerate(bad_values):
                with self.subTest(idx=idx):
                    rec = {"kind": "executed", "action": "click",
                           "instruction": "click", "result_index": idx,
                           "action_args": value}
                    with open(path, "w") as fh:
                        fh.write(json.dumps(rec) + "\n")
                    with self.assertRaises(ReplayError) as ctx:
                        load_records(path)
                    self.assertEqual(ctx.exception.line, 1)
                    self.assertIn(f"{path}:1:", str(ctx.exception))
                    self.assertIn("action_args", str(ctx.exception))
                    self.assertIn("non-finite", str(ctx.exception))


    def test_null_ts_accepted_and_invalid_ts_does_not_echo_string(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            rec = {"kind": "executed", "action": "click x=1 y=2",
                   "instruction": "click", "result_index": 0, "ts": None}
            _write_records(path, [rec])
            self.assertEqual(load_records(path), [rec])
            rec["ts"] = "secret-value-should-not-leak"
            _write_records(path, [rec])
            with self.assertRaises(ReplayError) as ctx:
                load_records(path)
            err = ctx.exception
            self.assertEqual(err.line, 1)
            self.assertIn(f"{path}:1:", str(err))
            self.assertIn("ts", str(err))
            self.assertNotIn("secret-value", str(err))
            self.assertIn("str", str(err))


    def test_nul_path_raises_replay_error(self):
        bad_path = "bad\x00path.jsonl"
        with self.assertRaises(ReplayError) as ctx:
            load_records(bad_path)
        err = ctx.exception
        self.assertEqual(err.path, bad_path)
        self.assertIn("invalid path", str(err))
        with self.assertRaises(ReplayError):
            replay_events(bad_path)


    def test_replay_script_argument_validation(self):
        r = subprocess.run(
            [sys.executable, SCRIPT],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")
        self.assertIn("usage:", r.stderr)
        with tempfile.TemporaryDirectory() as d:
            one = os.path.join(d, "one.jsonl")
            two = os.path.join(d, "two.jsonl")
            r = subprocess.run(
                [sys.executable, SCRIPT, one, two],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, "")
            self.assertIn("extra", r.stderr)
            self.assertIn("usage:", r.stderr)


if __name__ == "__main__":
    unittest.main()
