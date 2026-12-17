"""Integration tests for structured logging in auxiliary modules."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from openskydive import instant
from openskydive import logging_utils as lu
from openskydive import netpolicy
from openskydive import replay
from openskydive import wlpointer
from openskydive import wlvirtual
from openskydive.frames import BackendUnavailable
from openskydive.privacy import (
    CaptureScope,
    FrameGuard,
    NoTargetWindow,
    PrivacyError,
    TargetBinding,
    TargetCandidate,
    plan_capture,
    resolve_target,
)


def _addr(ip, port=8765, family=socket.AF_INET):
    sockaddr = (ip, port)
    if family == socket.AF_INET6:
        sockaddr = (ip, port, 0, 0)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


class _AuxLogCase(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-aux-log-")
        self.tmp = Path(self._tmp.name)
        self._saved_env = {}
        for key in (
            "OPENSKYDIVE_LOG_DIR",
            "XDG_STATE_HOME",
            "OPENSKYDIVE_LOG_BODIES",
            "HOME",
        ):
            self._saved_env[key] = os.environ.get(key)
        os.environ["OPENSKYDIVE_LOG_DIR"] = str(self.tmp / "env-logs")
        os.environ["HOME"] = str(self.tmp / "home")
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("OPENSKYDIVE_LOG_BODIES", None)
        self.log_dir = self.tmp / "logs"
        self.state = None

    def tearDown(self):
        try:
            lu.shutdown_logging()
        finally:
            try:
                lu._context_var.set({})
            except Exception:
                pass
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self._tmp.cleanup()

    def configure(self, *, log_bodies=True):
        self.state = lu.configure_logging(
            log_dir=self.log_dir,
            log_bodies=log_bodies,
            console_level=logging.CRITICAL,
        )
        return self.state

    def records(self):
        path = Path(self.state.jsonl_path)
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def raw(self):
        path = Path(self.state.jsonl_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def text_log(self):
        path = Path(self.state.text_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def events(self):
        return [rec["event"] for rec in self.records()]

    def records_for(self, event, *, type_=None):
        return [
            rec for rec in self.records()
            if rec.get("event") == event
            and (type_ is None or rec.get("type") == type_)
        ]

    def assert_secret_absent(self, *secrets):
        raw = self.raw()
        text = self.text_log()
        for secret in secrets:
            self.assertNotIn(secret, raw, f"secret leaked into JSONL: {secret!r}")
            self.assertNotIn(secret, text, f"secret leaked into text log: {secret!r}")


class TestInstantLogging(_AuxLogCase):
    def test_match_miss_and_planning_events(self):
        self.configure()
        secret = "sk-instantsecret1234567890"
        matched = instant.match('type "' + secret + '"')
        self.assertIsNotNone(matched)
        scroll = instant.match("scroll down 2")
        self.assertEqual((scroll.kind, scroll.direction, scroll.amount),
                         ("scroll", "down", 2))
        self.assertIsNone(instant.match("type a reply to Anna"))
        self.assertIsNone(instant.match(""))

        click = instant.match("click")
        self.assertEqual(instant.plan(click, 320, 200, pointer=None), [])
        actions = instant.plan(click, 320, 200, pointer=(160, 100))
        self.assertEqual(actions[0].kind, "click")
        typed_actions = instant.plan(matched, 320, 200)
        self.assertEqual(typed_actions[0].kind, "type")

        records = self.records()
        self.assertTrue(records)
        self.assertTrue(all(r["type"] == "instant" for r in records))
        matched_recs = self.records_for("matched")
        self.assertEqual(len(matched_recs), 3)
        type_rec = next(r for r in matched_recs if r["data"]["kind"] == "type")
        self.assertEqual(type_rec["data"]["text_chars"], len(secret))
        self.assertIn("[redacted]", type_rec["data"]["text"])
        self.assertIn("[redacted]", type_rec["data"]["instruction"])
        scroll_rec = next(r for r in matched_recs if r["data"]["kind"] == "scroll")
        self.assertEqual((scroll_rec["data"]["direction"],
                          scroll_rec["data"]["amount"]), ("down", 2))
        miss_recs = self.records_for("miss")
        reasons = {r["data"]["reason"] for r in miss_recs}
        self.assertIn("type_task_like", reasons)
        self.assertIn("empty", reasons)
        empty_rec = next(r for r in miss_recs if r["data"]["reason"] == "empty")
        self.assertEqual(empty_rec["level"], "DEBUG")
        planned = self.records_for("planned")
        self.assertEqual(len(planned), 2)
        kinds = {r["data"]["intent_kind"] for r in planned}
        self.assertEqual(kinds, {"click", "type"})
        click_plan = next(r for r in planned if r["data"]["intent_kind"] == "click")
        self.assertEqual(click_plan["data"]["actions"][0]["args"],
                         {"x": 160, "y": 100})
        plan_empty = self.records_for("plan_empty")
        self.assertEqual(plan_empty[0]["data"]["reason"], "no_pointer")
        self.assertEqual(plan_empty[0]["data"]["intent_kind"], "click")
        self.assert_secret_absent(secret)

    def test_bodies_disabled_omits_instruction_text_and_action_body(self):
        self.configure(log_bodies=False)
        body = "private-typed-body-12345"
        intent = instant.match('type "' + body + '"')
        self.assertIsNotNone(intent)
        actions = instant.plan(intent, 320, 200)
        self.assertEqual(actions[0].args["text"], body)

        matched = self.records_for("matched")[0]
        self.assertNotIn("instruction", matched["data"])
        self.assertNotIn("text", matched["data"])
        self.assertEqual(matched["data"]["text_chars"], len(body))
        planned = self.records_for("planned")[0]
        self.assertNotIn(body, json.dumps(planned["data"]))
        self.assertEqual(planned["data"]["actions"][0]["args"]["text_chars"], len(body))
        self.assertNotIn("text", planned["data"]["actions"][0]["args"])
        self.assertNotIn(body, self.raw())
        self.assertNotIn(body, self.text_log())


class TestReplayLogging(_AuxLogCase):
    @staticmethod
    def _valid_records():
        return [
            {
                "kind": "executed",
                "action": "scroll amount=2 direction='down'",
                "instruction": "scroll down 2",
                "input_mode": "text",
                "result_index": 0,
                "action_args": {"direction": "down", "amount": 2},
            }
        ]

    def _write(self, path, records, extra_raw=""):
        with open(path, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")
            fh.write(extra_raw)

    def test_load_and_replay_match_and_mismatch_events(self):
        self.configure()
        path = self.tmp / "events.jsonl"
        self._write(path, self._valid_records())
        loaded = replay.load_records(path)
        self.assertEqual(len(loaded), 1)
        results = replay.replay_events(path)
        self.assertTrue(results[0]["matched"], results)

        # Tamper with the recorded action to produce a mismatch.
        bad = self._valid_records()
        bad[0]["action"] = "scroll amount=99 direction='up'"
        self._write(path, bad)
        mismatch = replay.replay_events(path)
        self.assertFalse(mismatch[0]["matched"])

        events = self.events()
        self.assertIn("load_start", events)
        self.assertIn("load_complete", events)
        self.assertIn("replay_start", events)
        self.assertIn("replay_prepared", events)
        self.assertIn("instruction_replayed", events)
        self.assertIn("replay_complete", events)
        complete = self.records_for("replay_complete")
        self.assertEqual(len(complete), 2)
        self.assertTrue(complete[0]["data"]["all_matched"])
        self.assertFalse(complete[1]["data"]["all_matched"])
        self.assertEqual(complete[0]["data"]["instruction_count"], 1)
        instr = self.records_for("instruction_replayed")
        self.assertTrue(instr[0]["data"]["matched"])
        self.assertFalse(instr[1]["data"]["matched"])
        self.assertIn("actions", instr[1]["data"]["mismatches"])
        self.assertEqual(instr[0]["data"]["recorded"],
                         ["scroll amount=2 direction='down'"])
        self.assertEqual(instr[0]["data"]["replayed"],
                         ["scroll amount=2 direction='down'"])
        replay_records = [
            r for r in self.records() if r.get("component") == "replay"
        ]
        self.assertTrue(all(r["type"] == "replay" for r in replay_records))
        self.assertFalse(self.records_for("replay_failed"))

    def test_invalid_json_and_validation_errors_do_not_log_raw_content(self):
        self.configure()
        secret = "SUPERSECRETMALFORMED123"
        path = self.tmp / "bad.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"kind": "executed", "instruction": "' + secret + '", broken\n')
        with self.assertRaises(replay.ReplayError):
            replay.load_records(path)
        invalid = self.records_for("invalid_json")
        self.assertEqual(len(invalid), 1)
        self.assertEqual(invalid[0]["data"]["line"], 1)
        self.assertEqual(invalid[0]["data"]["reason"], "invalid_json")
        self.assert_secret_absent(secret)

        bad_type = self.tmp / "badtype.jsonl"
        with open(bad_type, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": ["executed"],
                                 "text": secret}) + "\n")
        with self.assertRaises(replay.ReplayError):
            replay.load_records(bad_type)
        validation = self.records_for("validation_error")
        self.assertEqual(len(validation), 1)
        self.assertIn("kind", validation[0]["data"]["reason"])
        self.assert_secret_absent(secret)

        missing = self.tmp / "missing.jsonl"
        with self.assertRaises(replay.ReplayError):
            replay.load_records(missing)
        failed = self.records_for("load_failed")
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["data"]["reason"], "file_not_found")
        self.assertEqual(failed[0]["data"]["path"], str(missing))

    def test_partial_trailing_record_and_empty_recording(self):
        self.configure()
        path = self.tmp / "partial.jsonl"
        secret = "TRAILINGSECRET98765"
        self._write(path, self._valid_records(),
                    extra_raw='{"kind":"executed","text":"' + secret + '\n')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            records = replay.load_records(path, partial=True)
        self.assertEqual(len(records), 1)
        self.assertTrue(any("truncated" in str(w.message) for w in caught))
        skipped = self.records_for("trailing_skipped")
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["data"]["line"], 2)
        self.assertEqual(skipped[0]["data"]["reason"], "invalid_json")
        self.assert_secret_absent(secret)

        empty = self.tmp / "empty.jsonl"
        empty.write_text("\n\n", encoding="utf-8")
        with self.assertRaises(replay.ReplayError):
            replay.replay_events(empty)
        rejected = self.records_for("replay_failed")
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["data"]["reason"], "no_records")

    def test_bodies_disabled_omits_instruction_and_action_text(self):
        self.configure(log_bodies=False)
        path = self.tmp / "events.jsonl"
        self._write(path, self._valid_records())
        results = replay.replay_events(path)
        self.assertTrue(results[0]["matched"], results)
        instr = self.records_for("instruction_replayed")[0]
        self.assertNotIn("instruction", instr["data"])
        self.assertNotIn("recorded", instr["data"])
        self.assertNotIn("replayed", instr["data"])
        self.assertEqual(instr["data"]["recorded_count"], 1)
        self.assertEqual(instr["data"]["replayed_count"], 1)
        self.assertNotIn("scroll down 2", self.raw())


class TestPrivacyLogging(_AuxLogCase):
    APP = TargetBinding(pid=42, start_time=1000, name="FixtureApp")
    OTHER = TargetBinding(pid=7, start_time=5, name="OtherApp")

    def test_resolve_success_miss_ambiguous_empty_and_masking(self):
        self.configure()
        candidates = [
            TargetCandidate(pid=10, name="gedit", start_time=100),
            TargetCandidate(pid=20, name="firefox", start_time=200),
            TargetCandidate(pid=30, name="firefox", start_time=300),
        ]
        secret = "sk-privacyquery123456"
        binding = resolve_target(secret, [
            TargetCandidate(pid=10, name=secret, start_time=100)
        ])
        self.assertEqual(binding.pid, 10)
        with self.assertRaises(PrivacyError):
            resolve_target(" ", candidates)
        with self.assertRaises(PrivacyError):
            resolve_target("missing", candidates)
        with self.assertRaises(PrivacyError):
            resolve_target("firefox", candidates)
        with self.assertRaises(PrivacyError):
            resolve_target("pid:x", candidates)
        with self.assertRaises(PrivacyError):
            resolve_target("pid:999", candidates)

        resolved = self.records_for("resolved")
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["data"]["pid"], 10)
        self.assertEqual(resolved[0]["data"]["start_time"], 100)
        self.assertEqual(resolved[0]["data"]["mode"], "name")
        refused = self.records_for("resolve_refused")
        reasons = [r["data"]["reason"] for r in refused]
        self.assertIn("empty_query", reasons)
        self.assertIn("no_match", reasons)
        self.assertIn("ambiguous", reasons)
        self.assertIn("bad_pid_query", reasons)
        ambiguous = next(r for r in refused if r["data"]["reason"] == "ambiguous")
        self.assertEqual(ambiguous["data"]["instance_count"], 2)
        self.assertEqual(sorted(ambiguous["data"]["pids"]), [20, 30])
        self.assert_secret_absent(secret)

        # Sensitive window-like titles are masked, not just credential-redacted.
        masked = resolve_target("my password manager", [
            TargetCandidate(pid=50, name="My Password Manager", start_time=500)
        ])
        self.assertEqual(masked.pid, 50)
        masked_rec = self.records_for("resolved")[-1]["data"]
        self.assertEqual(masked_rec["name"], "[secure window]")
        self.assertEqual(masked_rec["query"], "[secure window]")
        self.assertNotIn("Password Manager", self.raw())

    def test_capture_plan_created_and_no_target_window_events(self):
        self.configure()
        full = plan_capture((1920, 1080), [], CaptureScope(mode="full"))
        self.assertEqual(full.region, (0, 0, 1920, 1080))
        scope = CaptureScope(binding=self.APP)
        windows = [
            {"owner": self.APP, "rect": [100, 100, 400, 300], "on_screen": True},
            {"owner": self.APP, "rect": [600, 120, 100, 100], "on_screen": True},
            {"owner": self.OTHER, "rect": [0, 0, 1920, 1080], "on_screen": True},
            {"owner": self.APP, "rect": [900, 900, 50, 50], "on_screen": False},
        ]
        private = plan_capture((1920, 1080), windows, scope)
        self.assertEqual(private.windows, 2)
        with self.assertRaises(NoTargetWindow):
            plan_capture((200, 200), [], scope)
        with self.assertRaises(NoTargetWindow):
            plan_capture(
                (200, 200),
                [{"owner": self.OTHER, "rect": [10, 10, 20, 20],
                  "on_screen": True}],
                scope)

        created = self.records_for("plan_created")
        self.assertEqual(len(created), 2)
        full_rec, private_rec = created
        self.assertEqual(full_rec["data"]["mode"], "full")
        self.assertEqual(full_rec["data"]["canvas_size"], [1920, 1080])
        self.assertEqual(full_rec["data"]["region"], [0, 0, 1920, 1080])
        self.assertEqual(private_rec["data"]["mode"], "private")
        self.assertEqual(private_rec["data"]["canvas_size"], [1920, 1080])
        self.assertEqual(private_rec["data"]["windows"], 2)
        self.assertEqual(private_rec["data"]["input_window_count"], 4)
        self.assertEqual(private_rec["data"]["filtered_hidden"], 2)
        self.assertEqual(private_rec["data"]["pid"], 42)
        self.assertEqual(private_rec["data"]["region_size"], [616, 316])
        failed = self.records_for("plan_failed")
        self.assertEqual(len(failed), 2)
        self.assertEqual(failed[0]["data"]["reason"], "no_visible_target_window")
        self.assertEqual(failed[0]["data"]["kept_count"], 0)
        self.assertEqual(failed[0]["data"]["canvas_size"], [200, 200])
        self.assertEqual(failed[1]["data"]["reason"], "no_visible_target_window")
        self.assertEqual(failed[1]["data"]["input_window_count"], 1)
        self.assertEqual(failed[1]["data"]["filtered_hidden"], 1)

    def test_frame_guard_latches_logged_once_with_causes(self):
        self.configure()

        class Probe:
            def __init__(self, value):
                self.value = value

            def start_time(self, pid):
                return self.value

        guard = FrameGuard(CaptureScope(binding=self.APP))
        self.assertFalse(guard.allow(self.OTHER, Probe(1000)))
        self.assertFalse(guard.allow(self.OTHER, Probe(1000)))
        self.assertFalse(guard.allow(self.APP, Probe(1000)))

        start_mismatch = TargetBinding(pid=42, start_time=2000)
        FrameGuard(CaptureScope(binding=self.APP)).allow(
            start_mismatch, Probe(1000))

        window_bound = TargetBinding(pid=42, start_time=1000, window_id=11)
        FrameGuard(CaptureScope(binding=window_bound)).allow(
            {"pid": 42, "start_time": 1000, "window_id": 12}, Probe(1000))

        FrameGuard(CaptureScope(binding=self.APP)).allow(
            self.APP, Probe(2000))
        FrameGuard(CaptureScope(binding=self.APP)).allow(
            self.APP, Probe(None))

        latched = self.records_for("frame_guard_latched")
        causes = [r["data"]["cause"] for r in latched]
        self.assertEqual(len(latched), 5)
        self.assertEqual(causes, [
            "owner_pid_mismatch",
            "owner_start_time_mismatch",
            "window_id_mismatch",
            "pid_reused",
            "target_exited",
        ])
        self.assertEqual(latched[0]["data"]["reason"],
                         "frame not from the bound target")
        self.assertEqual(latched[3]["data"]["reason"],
                         "target exited or its pid was reused")
        self.assertEqual(latched[3]["data"]["current_start_time"], 2000)
        self.assertEqual(latched[3]["data"]["pid"], 42)
        self.assertEqual(latched[3]["data"]["owner_pid"], 42)
        self.assertTrue(all(r["type"] == "privacy" for r in latched))


class TestNetpolicyLogging(_AuxLogCase):
    def test_userinfo_rejection_does_not_leak_credentials_or_query(self):
        self.configure()
        secret_pw = "supersecretpw12345"
        secret_token = "tok-abcdef123456789"
        url = (f"ws://alice:{secret_pw}@127.0.0.1:8765/ws"
               f"?token={secret_token}#frag-secret999")
        with self.assertRaises(netpolicy.URLPolicyError):
            netpolicy.validate_loopback_url(url)
        rejected = self.records_for("url_rejected")
        self.assertEqual(len(rejected), 1)
        data = rejected[0]["data"]
        self.assertEqual(data["operation"], "loopback_url")
        self.assertEqual(data["reason"], "URL must not include credentials/userinfo")
        self.assertEqual(data["scheme"], "ws")
        self.assertEqual(data["host"], "127.0.0.1")
        self.assertEqual(data["port"], 8765)
        self.assertTrue(data["has_userinfo"])
        self.assertTrue(data["has_query"])
        self.assertTrue(data["has_fragment"])
        self.assertEqual(data["allowed_schemes"], ["ws"])
        self.assertIsNone(data["resolved_loopback"])
        self.assert_secret_absent(
            secret_pw, secret_token, "frag-secret999", "alice", url)

    def test_non_loopback_dns_and_syntax_rejections_have_safe_fields(self):
        self.configure()
        with mock.patch(
                "openskydive.netpolicy.socket.getaddrinfo",
                return_value=[_addr("203.0.113.10")]):
            with self.assertRaises(netpolicy.URLPolicyError):
                netpolicy.validate_local_provider_url(
                    "http://203.0.113.10:8080/v1/chat?key=QUERYSECRET123")
        with mock.patch(
                "openskydive.netpolicy.socket.getaddrinfo",
                side_effect=socket.gaierror("no dns")):
            with self.assertRaises(netpolicy.URLPolicyError):
                netpolicy.validate_loopback_url("ws://localhost:8765/ws")
        with self.assertRaises(netpolicy.URLPolicyError):
            netpolicy.validate_loopback_url("")
        with self.assertRaises(netpolicy.URLPolicyError):
            netpolicy.validate_loopback_url(None)
        with mock.patch(
                "openskydive.netpolicy.socket.getaddrinfo",
                return_value=[_addr("127.0.0.1")]):
            with self.assertRaises(netpolicy.URLPolicyError):
                netpolicy.validate_realtime_ws_url("wss://127.0.0.1:8765/ws")
        with mock.patch(
                "openskydive.netpolicy.socket.getaddrinfo",
                return_value=[_addr("203.0.113.10")]):
            with self.assertRaises(netpolicy.URLPolicyError):
                netpolicy.validate_realtime_ws_url("ws://203.0.113.10/ws")
        with self.assertRaises(netpolicy.URLPolicyError):
            netpolicy.validate_loopback_url("ftp://127.0.0.1:21/ws")

        rejected = self.records_for("url_rejected")
        self.assertEqual(len(rejected), 7)
        # Check each rejection has a reason and no raw URL/query secret.
        for rec in rejected:
            self.assertTrue(rec["data"]["reason"])
            self.assertNotIn("QUERYSECRET123", json.dumps(rec))
        self.assert_secret_absent("QUERYSECRET123")
        # Specific safe metadata checks.
        by_index = rejected
        self.assertEqual(by_index[0]["data"]["reason"],
                         "URL host must be a loopback address")
        self.assertEqual(by_index[0]["data"]["resolved_loopback"], False)
        self.assertEqual(by_index[0]["data"]["allowed_schemes"],
                         ["http", "https"])
        self.assertIn("resolve", by_index[1]["data"]["reason"])
        self.assertIsNone(by_index[1]["data"]["resolved_loopback"])
        self.assertIn("non-empty", by_index[2]["data"]["reason"])
        self.assertEqual(by_index[2]["data"]["url_type"], "str")
        self.assertEqual(by_index[3]["data"]["url_type"], "NoneType")
        self.assertIn("ws://", by_index[4]["data"]["reason"])
        self.assertEqual(by_index[4]["data"]["resolved_loopback"], True)
        self.assertIn("wss://", by_index[5]["data"]["reason"])
        self.assertEqual(by_index[5]["data"]["resolved_loopback"], False)
        self.assertIn("scheme", by_index[6]["data"]["reason"])
        self.assertEqual(by_index[6]["data"]["scheme"], "ftp")

    def test_success_logged_at_debug_with_safe_fields(self):
        self.configure()
        parsed = netpolicy.validate_loopback_url("ws://127.0.0.1:8765/ws")
        self.assertEqual(parsed.port, 8765)
        validated = self.records_for("url_validated")
        self.assertEqual(len(validated), 1)
        self.assertEqual(validated[0]["level"], "DEBUG")
        data = validated[0]["data"]
        self.assertEqual(data["operation"], "loopback_url")
        self.assertEqual(data["scheme"], "ws")
        self.assertEqual(data["host"], "127.0.0.1")
        self.assertEqual(data["port"], 8765)
        self.assertEqual(data["resolved_loopback"], True)
        self.assertFalse(self.records_for("url_rejected"))

    def test_repeated_successful_validation_logs_once_per_state(self):
        self.configure()
        for _ in range(5):
            netpolicy.validate_loopback_url("ws://127.0.0.1:8765/ws")
        self.assertEqual(len(self.records_for("url_validated")), 1)


class _FakeWlVirtual:
    @staticmethod
    def client():
        client = object.__new__(wlvirtual.WlVirtualKeyboardClient)
        client._lock = threading.RLock()
        client._sock = object()
        client._vk_id = 5
        client._t0 = time.monotonic()
        client._held_keys = []
        client._held_mods = 0
        client.last_cleanup_errors = []
        client._ensure_connected = lambda: None
        client._roundtrip = lambda: None
        client.sent = []

        def fake_send(obj, opcode, args=b"", fds=None):
            client.sent.append((obj, opcode, bytes(args)))

        client._send = fake_send
        return client


class _FakeWlPointer:
    @staticmethod
    def client():
        client = object.__new__(wlpointer.WlVirtualPointerClient)
        client._lock = threading.RLock()
        client._sock = object()
        client._ptr_id = 7
        client._pos = (100, 100)
        client._extent = (1280, 720)
        client._t0 = time.monotonic()
        client._held_buttons = []
        client.last_cleanup_errors = []
        client._ensure_connected = lambda: None
        client.calls = []

        def fake_send(obj, opcode, args=b""):
            client.calls.append((obj, opcode, bytes(args)))

        client._send = fake_send
        return client


class TestWaylandLogging(_AuxLogCase):
    def test_wlvirtual_actions_cleanup_and_failures_are_logged_redacted(self):
        self.configure()
        secret = "sk-waylandsecret123456"
        client = _FakeWlVirtual.client()
        with mock.patch("openskydive.wlvirtual.time.sleep", lambda _s: None):
            client.type_text("Hi")
            client.key_down(29, modifiers=4)
            client.key_up(29)
            client.press_key(("ctrl", "c"))
            client.release_all()
            client.let_go()
        complete = self.records_for("action_complete")
        actions = [r["data"]["action"] for r in complete]
        self.assertIn("type_text", actions)
        self.assertIn("press_key", actions)
        self.assertIn("key_down", actions)
        self.assertIn("key_up", actions)
        type_rec = next(r for r in complete if r["data"]["action"] == "type_text")
        self.assertEqual(type_rec["data"]["text"], "Hi")
        self.assertIn("duration_ms", type_rec["data"])
        press_rec = next(r for r in complete if r["data"]["action"] == "press_key")
        self.assertEqual(press_rec["data"]["keys"], ["ctrl", "c"])
        self.assertEqual(press_rec["data"]["main_code"], 46)
        self.assertTrue(self.records_for("release_all"))
        self.assertTrue(self.records_for("let_go"))

        # Failure path: OSError message carries a secret which must be scrubbed.
        failing = _FakeWlVirtual.client()

        def fail_send(obj, opcode, args=b"", fds=None):
            raise OSError(f"send failed {secret}")

        failing._send = fail_send
        with self.assertRaises(OSError):
            failing.type_text("A")
        with self.assertRaises(OSError):
            failing.key_down(29)
        failed = self.records_for("action_failed")
        self.assertEqual([r["data"]["action"] for r in failed],
                         ["type_text", "key_down"])
        self.assertEqual(failed[0]["data"]["error_type"], "OSError")
        self.assertIn("[redacted]", failed[0]["data"]["error"])
        self.assert_secret_absent(secret)

        # cleanup failure during release_all and constructor rejection.
        cleanup = _FakeWlVirtual.client()
        cleanup._held_keys = [29]
        cleanup._held_mods = 4
        cleanup._send = fail_send
        released = cleanup.release_all()
        self.assertEqual(released, [("key", 29), ("mods", 4)])
        cleanup_rec = self.records_for("cleanup_failed")
        self.assertEqual(cleanup_rec[-1]["data"]["action"], "release_all")
        self.assertEqual(cleanup_rec[-1]["data"]["error_count"], 2)
        self.assert_secret_absent(secret)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                wlvirtual.WlVirtualKeyboardClient()
        rejected = self.records_for("connect_rejected")
        self.assertEqual(rejected[-1]["data"]["reason"],
                         "missing_wayland_display")

        with self.assertRaises(ValueError):
            wlvirtual.WlVirtualKeyboardClient._key_plan(("hyperkey", "c"))
        plan_failed = self.records_for("key_plan_failed")
        self.assertEqual(plan_failed[-1]["data"]["reason"],
                         "unsupported_modifier")
        self.assertEqual(plan_failed[-1]["data"]["keys"],
                         ["hyperkey", "c"])

    def test_wlvirtual_bodies_disabled_omits_typed_text(self):
        self.configure(log_bodies=False)
        body = "PRIVATEWAYLANDTEXT42"
        client = _FakeWlVirtual.client()
        with mock.patch("openskydive.wlvirtual.time.sleep", lambda _s: None):
            client.type_text(body)
        rec = next(r for r in self.records_for("action_complete")
                   if r["data"]["action"] == "type_text")
        self.assertNotIn("text", rec["data"])
        self.assertEqual(rec["data"]["text_chars"], len(body))
        self.assertNotIn(body, self.raw())

    def test_wlpointer_actions_cleanup_and_failures_are_logged_redacted(self):
        self.configure()
        secret = "sk-pointersecret123456"
        client = _FakeWlPointer.client()
        with mock.patch("openskydive.wlpointer.time.sleep", lambda _s: None):
            client.motion_to(10, 20)
            client.click_at(30, 40, button=wlpointer.BTN_LEFT, count=2)
            client.drag(100, 100, 220, 180)
            client.scroll("up", 2)
        complete = self.records_for("action_complete")
        actions = [r["data"]["action"] for r in complete]
        self.assertEqual(actions,
                         ["motion_to", "click_at", "drag", "scroll"])
        click_rec = complete[1]["data"]
        self.assertEqual((click_rec["x"], click_rec["y"],
                          click_rec["button"], click_rec["count"]),
                         (30, 40, wlpointer.BTN_LEFT, 2))
        self.assertEqual(complete[2]["data"]["x2"], 220)
        self.assertEqual(complete[3]["data"]["direction"], "up")
        self.assertEqual(complete[3]["data"]["amount"], 2)
        self.assertTrue(all("duration_ms" in r["data"] for r in complete))

        failing = _FakeWlPointer.client()

        def fail_send(obj, opcode, args=b""):
            raise OSError(f"pointer send failed {secret}")

        failing._send = fail_send
        with self.assertRaises(OSError):
            failing.motion_to(1, 2)
        with self.assertRaises(OSError):
            failing.click_at(1, 2)
        with self.assertRaises(OSError):
            failing.drag(1, 2, 3, 4)
        with self.assertRaises(OSError):
            failing.scroll("down", 1)
        failed = self.records_for("action_failed")
        self.assertEqual(
            [r["data"]["action"] for r in failed],
            ["motion_to", "click_at", "drag", "scroll"])
        self.assertEqual(failed[-1]["data"]["error_type"], "OSError")
        self.assertIn("[redacted]", failed[-1]["data"]["error"])

        # Cleanup failure path (release fails with secret in error).
        cleanup = _FakeWlPointer.client()
        cleanup._held_buttons = [272]
        cleanup._send = fail_send
        self.assertEqual(cleanup.release_all(), [("button", 272)])
        cleanup_recs = self.records_for("cleanup_failed")
        self.assertEqual(cleanup_recs[-1]["data"]["action"], "release_all")
        self.assertEqual(cleanup_recs[-1]["data"]["error_count"], 1)
        self.assertEqual(cleanup.let_go(), [])
        self.assertTrue(self.records_for("let_go"))
        self.assert_secret_absent(secret)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                wlpointer.WlVirtualPointerClient()
        rejected = self.records_for("connect_rejected")
        self.assertEqual(rejected[-1]["data"]["reason"],
                         "missing_wayland_display")


class TestUnconfiguredSilence(_AuxLogCase):
    def test_no_logs_or_stderr_before_configure_logging(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(instant.match("type a reply to Anna"))
            self.assertIsNone(instant.match(""))
            with self.assertRaises(netpolicy.URLPolicyError):
                netpolicy.validate_loopback_url("ws://user:pw12345678@127.0.0.1/ws")
            with self.assertRaises(PrivacyError):
                resolve_target(" ", [])
            with self.assertRaises(NoTargetWindow):
                plan_capture((100, 100), [], CaptureScope(
                    binding=TargetBinding(pid=1, start_time=2, name="A")))
            with self.assertRaises(replay.ReplayError):
                replay.load_records(self.tmp / "does-not-exist.jsonl")
            self.assertIsNone(lu.get_logging_state())
        self.assertEqual(err.getvalue(), "")
        self.assertFalse((self.tmp / "env-logs").exists())
        self.assertFalse(self.log_dir.exists())


if __name__ == "__main__":
    unittest.main()
