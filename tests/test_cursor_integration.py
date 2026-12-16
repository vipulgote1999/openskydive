"""Integration tests for the Freefall-style system cursor overlay.

Covers AgentSession hooks, CLI selection/flags/env, lifecycle cleanup on
every exit path, and CLI structured-logging initialization.  All tests are
headless (mocks/headless overlays only; no X windows are created).
"""
from __future__ import annotations

import io
import json
import logging
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openskydive import __version__
from openskydive import cli
from openskydive import logging_utils as lu
from openskydive.actions import Action
from openskydive.cursor_overlay import (
    CursorState,
    HeadlessCursorOverlay,
)
from openskydive.frames import BackendUnavailable, SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig
from openskydive.verify import VerificationResult


class RecordingCursorOverlay(HeadlessCursorOverlay):
    """Headless renderer that records every integration hook call."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def _rec(self, name, *args):
        self.calls.append((name,) + args)

    def on_event(self, kind, text="", args=None):
        self._rec("on_event", kind, text, args)
        return HeadlessCursorOverlay.on_event(self, kind, text, args)

    handle_event = on_event

    def on_listening(self, active, level=None):
        self._rec("on_listening", active, level)
        return HeadlessCursorOverlay.set_listening(self, active, level)

    set_listening = on_listening

    def on_thinking(self):
        self._rec("on_thinking")
        return HeadlessCursorOverlay.on_thinking(self)

    def on_verifier_thinking(self):
        self._rec("on_verifier_thinking")
        return HeadlessCursorOverlay.on_verifier_thinking(self)

    def on_action(self, action, args=None):
        self._rec("on_action", action)
        return HeadlessCursorOverlay.on_action(self, action, args)

    def on_pause(self, text=""):
        self._rec("on_pause", text)
        return HeadlessCursorOverlay.on_pause(self, text)

    def on_resume(self):
        self._rec("on_resume")
        return HeadlessCursorOverlay.on_resume(self)

    def on_idle(self):
        self._rec("on_idle")
        return HeadlessCursorOverlay.on_idle(self)

    def on_error(self, msg=""):
        self._rec("on_error", msg)
        return HeadlessCursorOverlay.on_error(self, msg)

    def on_done(self, text=""):
        self._rec("on_done", text)
        return HeadlessCursorOverlay.on_done(self, text)

    def names(self):
        return [c[0] for c in self.calls]


class StubProvider:
    name = "stub"

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def plan(self, instruction, frame, history):
        self.calls += 1
        remaining = [a for a in self.actions if a.describe() not in history]
        return remaining[:1]


class OneClickProvider:
    name = "one-click"

    def __init__(self, on_plan=None):
        self.calls = 0
        self.on_plan = on_plan

    def plan(self, instruction, frame, history):
        if self.on_plan is not None:
            self.on_plan()
        self.calls += 1
        if self.calls == 1:
            return [Action("click", {"x": 42, "y": 77}, "p")]
        return []


class FakeVerifier:
    name = "fake-verifier"

    def __init__(self, result=None, error=None, on_verify=None):
        self.result = result if result is not None else VerificationResult(
            verified=True, reason="done", confidence=0.9, backend="fake")
        self.error = error
        self.on_verify = on_verify
        self.states = []

    def verify(self, instruction, frame=None, history=None,
               result_events=None, attempts=1):
        if self.on_verify is not None:
            self.on_verify(self)
        if self.error is not None:
            raise self.error
        return self.result


def _make_session(provider=None, verifier=None, backend=None, *,
                  cursor=None, guard=None, **cfg):
    cfg.setdefault("fps", 50)
    cfg.setdefault("takeover_pause_timeout", 0.15)
    cfg.setdefault("frame_wait_timeout", 0.05)
    cfg.setdefault("post_action_settle_s", 0.0)
    cfg.setdefault("instant_commands", False)
    cfg.setdefault("verifier", verifier)
    backend = backend or SyntheticInputBackend()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend,
        provider or StubProvider([]),
        guard=guard or SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(**cfg))
    rec = cursor if cursor is not None else RecordingCursorOverlay()
    session.cursor_overlay = rec
    return session, backend, rec


class TestSessionCursorHooks(unittest.TestCase):
    def test_listening_active_and_voice_level(self):
        s, _backend, rec = _make_session()
        s.start_listening(0.4)
        self.assertTrue(s.listening_active)
        self.assertIn(("on_listening", True, 0.4), rec.calls)
        self.assertEqual(rec.state, CursorState.LISTENING)
        self.assertAlmostEqual(rec.frame.level, 0.4, places=5)

        s._set_listening(0.85)
        self.assertIn(("on_listening", True, 0.85), rec.calls)
        self.assertAlmostEqual(rec.frame.level, 0.85, places=5)

        s.stop_listening()
        self.assertIn(("on_listening", False, None), rec.calls)
        self.assertNotEqual(rec.state, CursorState.LISTENING)

    def test_plan_thinking_preaction_working_and_verified_done(self):
        rec = RecordingCursorOverlay()
        provider_states = []

        def on_plan():
            provider_states.append(rec.state)

        provider = OneClickProvider(on_plan=on_plan)
        verifier_states = []
        verifier = FakeVerifier(
            on_verify=lambda v: verifier_states.append((rec.state, v)))
        s, backend, _ = _make_session(
            provider=provider, verifier=verifier, cursor=rec)

        execution_states = []
        orig_execute = s.executor.execute

        def execute(action):
            execution_states.append((rec.state, rec.frame.target))
            return orig_execute(action)

        s.executor.execute = execute
        result = s.run_instruction("click the button", input_mode="text")

        self.assertEqual(result.executed, ["click x=42 y=77"])
        self.assertTrue(result.verified)
        # Planning hook fires before the provider plan call.
        self.assertTrue(provider_states)
        self.assertTrue(all(state == CursorState.THINKING
                            for state in provider_states))
        self.assertIn("on_thinking", rec.names())
        # Pre-action hook fires before executor.execute -> working with target.
        self.assertEqual(len(execution_states), 1)
        self.assertEqual(execution_states[0][0], CursorState.WORKING)
        self.assertEqual(execution_states[0][1], (42.0, 77.0))
        actions = [c[1] for c in rec.calls if c[0] == "on_action"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].kind, "click")
        # Verifier thinking hook fires before verify and accepted -> done.
        self.assertEqual(len(verifier_states), 1)
        self.assertEqual(verifier_states[0][0], CursorState.THINKING)
        self.assertIn("on_verifier_thinking", rec.names())
        self.assertIn("on_event", rec.names())
        self.assertEqual(rec.state, CursorState.DONE)
        self.assertIn("planner-done", [e.kind for e in result.events])

    def test_planner_done_without_verifier_sets_done(self):
        s, backend, rec = _make_session(provider=StubProvider([
            Action("click", {"x": 3, "y": 4}, "p")]))
        result = s.run_instruction("click")
        self.assertTrue(backend.executed)
        self.assertIn("planner-done", [e.kind for e in result.events])
        self.assertEqual(rec.state, CursorState.DONE)

    def test_blocked_denied_dry_run_do_not_call_on_action(self):
        # blocked by safety guard
        s1, backend1, rec1 = _make_session(
            provider=StubProvider([
                Action("type", {"text": "rm -rf / "}, "p")]),
            max_steps=1)
        r1 = s1.run_instruction("anything")
        self.assertEqual(len(r1.blocked), 1)
        self.assertFalse(backend1.executed)
        self.assertNotIn("on_action", rec1.names())
        self.assertEqual(rec1.state, CursorState.ERROR)

        # denied risky action via confirmer
        s2, backend2, rec2 = _make_session(
            provider=MockProvider(), max_steps=1)
        r2 = s2.run_instruction("send message: hello")
        self.assertEqual(len(r2.denied), 1)
        self.assertFalse(backend2.executed)
        self.assertNotIn("on_action", rec2.names())
        self.assertEqual(rec2.state, CursorState.ERROR)

        # dry-run preview never triggers working / on_action
        s3, backend3, rec3 = _make_session(
            provider=StubProvider([Action("click", {"x": 5, "y": 5}, "p")]),
            mode="dry-run")
        r3 = s3.run_instruction("click the button")
        self.assertEqual(r3.would_execute, ["click x=5 y=5"])
        self.assertFalse(backend3.executed)
        self.assertNotIn("on_action", rec3.names())
        self.assertNotEqual(rec3.state, CursorState.WORKING)

    def test_error_states_from_failed_provider_unverified_and_verify_error(self):
        class FailingBackend(SyntheticInputBackend):
            def open_app(self, app):
                raise BackendUnavailable(f"no such app {app!r}")

        # action-failed
        s1, _b1, rec1 = _make_session(
            provider=StubProvider([Action("open_app", {"app": "nope"}, "p")]),
            backend=FailingBackend(), max_steps=1)
        r1 = s1.run_instruction("open nope")
        self.assertIn("action-failed", [e.kind for e in r1.events])
        self.assertEqual(rec1.state, CursorState.ERROR)
        self.assertIn(("on_event", "action-failed", "no such app 'nope'",
                       {"app": "nope"}),
                      [(c[0],) + c[1:3] + (c[3],) for c in rec1.calls
                       if c[0] == "on_event" and c[1] == "action-failed"])

        # provider-error
        class BoomProvider:
            name = "boom"

            def plan(self, instruction, frame, history):
                raise RuntimeError("provider down")

        s2, _b2, rec2 = _make_session(provider=BoomProvider())
        r2 = s2.run_instruction("do something")
        self.assertIn("provider-error", [e.kind for e in r2.events])
        self.assertEqual(rec2.state, CursorState.ERROR)

        # unverified (verifier rejects, no retries left)
        rejecting = FakeVerifier(VerificationResult(
            verified=False, reason="wrong target", confidence=0.1,
            backend="fake"))
        s3, _b3, rec3 = _make_session(
            provider=StubProvider([]), verifier=rejecting,
            max_re_verifications=0)
        r3 = s3.run_instruction("finish")
        self.assertIn("unverified", [e.kind for e in r3.events])
        self.assertEqual(r3.stopped_by, "unverified")
        self.assertEqual(rec3.state, CursorState.ERROR)

        # verify-error (verifier raises)
        crashing = FakeVerifier(error=RuntimeError("verifier broke"))
        s4, _b4, rec4 = _make_session(
            provider=StubProvider([]), verifier=crashing)
        r4 = s4.run_instruction("finish")
        self.assertIn("verify-error", [e.kind for e in r4.events])
        self.assertEqual(rec4.state, CursorState.ERROR)

    def test_takeover_stop_pause_and_resume_hooks(self):
        s, backend, rec = _make_session(provider=MockProvider())
        backend.simulate_user_move(5, 5)
        r = s.run_instruction("click at 10,10")
        self.assertEqual(r.stopped_by, "takeover")
        self.assertIn("on_pause", rec.names())
        self.assertEqual(rec.state, CursorState.PAUSED)
        s.resume()
        self.assertIn("on_resume", rec.names())
        self.assertEqual(rec.state, CursorState.THINKING)

        s2, _backend2, rec2 = _make_session()
        s2.stop()
        self.assertIn("on_pause", rec2.names())
        self.assertEqual(rec2.state, CursorState.PAUSED)

    def test_instant_action_skips_plan_thinking_but_calls_on_action(self):
        class NoPlanProvider:
            name = "no-plan"

            def plan(self, instruction, frame, history):
                raise AssertionError("instant command must skip provider plan")

        s, backend, rec = _make_session(
            provider=NoPlanProvider(), instant_commands=True)
        r = s.run_instruction("scroll down 2")
        self.assertTrue(backend.executed)
        self.assertIn("instant", [e.kind for e in r.events])
        self.assertIn("on_action", rec.names())
        self.assertNotIn("on_thinking", rec.names())

    def test_cursor_hook_exceptions_are_swallowed(self):
        class BrokenOverlay:
            def __getattr__(self, name):
                def _boom(*args, **kwargs):
                    raise RuntimeError(f"cursor hook {name} exploded")
                return _boom

        s, backend, _ = _make_session(provider=StubProvider([
            Action("click", {"x": 42, "y": 77}, "p")]))
        s.cursor_overlay = BrokenOverlay()
        r = s.run_instruction("click at 42,77")
        self.assertEqual(r.executed, ["click x=42 y=77"])
        self.assertIsNone(r.stopped_by)
        s.start_listening(0.2)
        s._set_listening(0.5)
        s.stop_listening()
        s.stop()
        s.resume()

    def test_audio_path_hooks(self):
        calls = []

        class AudioProvider:
            name = "audio-test"

            def plan_from_audio(self, chunks, frame, history):
                calls.append("plan")
                return [Action("click", {"x": 7, "y": 8}, "audio")]

        s, backend, rec = _make_session(provider=AudioProvider())
        r = s.run_audio_instruction([b"\x01\x02"])
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertIsNone(r.stopped_by)
        names = rec.names()
        self.assertIn("on_listening", names)
        self.assertIn("on_thinking", names)
        self.assertIn("on_action", names)
        think_idx = names.index("on_thinking")
        action_idx = names.index("on_action")
        self.assertLess(think_idx, action_idx)
        actions = [c[1] for c in rec.calls if c[0] == "on_action"]
        self.assertEqual(actions[0].args, {"x": 7, "y": 8})


class FakeCursorOverlay:
    def __init__(self, note="fake cursor overlay"):
        self.note = note
        self.started = False
        self.closed = 0
        self.stops = 0
        self.starts = 0
        self.calls = []

    def start(self):
        self.starts += 1
        self.started = True
        self.calls.append("start")
        return True

    def close(self):
        self.closed += 1
        self.started = False
        self.calls.append("close")

    def stop(self):
        self.stops += 1
        self.calls.append("stop")

    def status(self):
        return {
            "renderer": "x11",
            "available": True,
            "started": self.started,
            "closed": bool(self.closed),
        }


class FakeSession:
    def __init__(self):
        self.cursor_overlay = None


def _cursor_args(**overrides):
    values = dict(
        display_backend="auto", demo=False, cursor_overlay=None,
        backend="mock", overlay="headless",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _stdio_run(argv):
    out, err = io.StringIO(), io.StringIO()
    with patch_env({"OPENSKYDIVE_NO_OPENCODE_AUTH": "1"}):
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class patch_env:
    """Small deterministic environment patch helper (restores on exit)."""

    def __init__(self, updates, remove=()):
        self.updates = updates
        self.remove = remove
        self._saved = {}

    def __enter__(self):
        keys = set(self.updates) | set(self.remove)
        for k in keys:
            self._saved[k] = os.environ.get(k)
        for k in self.remove:
            os.environ.pop(k, None)
        os.environ.update(self.updates)
        return os.environ

    def __exit__(self, exc_type, exc, tb):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return False


class TestCliCursorSelection(unittest.TestCase):
    def _resolve(self, args, env_updates=None, env_remove=(), fake=None,
                 use_real_factory=False):
        session = FakeSession()
        notices = []
        fake = fake or FakeCursorOverlay()
        saved = {}
        keys = set((env_updates or {}).keys()) | set(env_remove)
        for k in keys:
            saved[k] = os.environ.get(k)
        for k in env_remove:
            os.environ.pop(k, None)
        os.environ.update(env_updates or {})
        try:
            if use_real_factory:
                real = cli.create_cursor_overlay
                patcher = mock.patch.object(
                    cli, "create_cursor_overlay", side_effect=real)
            else:
                patcher = mock.patch.object(
                    cli, "create_cursor_overlay", return_value=fake)
            with patcher as mocked:
                cli._resolve_cursor_for_session(args, session, notices)
            return session, notices, mocked, fake
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_auto_fake_x11_env_enables_factory_and_attaches(self):
        with mock.patch.dict(os.environ, {
                "DISPLAY": ":99", "OPENSKYDIVE_CURSOR_OVERLAY": "auto"},
                clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            session, notices, mocked, fake = self._resolve(_cursor_args())
        mocked.assert_called_once()
        kwargs = mocked.call_args.kwargs
        self.assertTrue(kwargs["enabled"])
        self.assertEqual(kwargs["renderer"], "auto")
        self.assertIs(session.cursor_overlay, fake)
        self.assertEqual(fake.starts, 1)
        self.assertTrue(notices[-1].startswith("cursor overlay: "))

    def test_no_cursor_overlay_flag_disables(self):
        fake = FakeCursorOverlay(note="disabled (headless)")
        session, notices, mocked, _ = self._resolve(
            _cursor_args(cursor_overlay=False), fake=fake)
        kwargs = mocked.call_args.kwargs
        self.assertFalse(kwargs["enabled"])
        self.assertEqual(kwargs["renderer"], "headless")
        self.assertIn("disabled by --no-cursor-overlay", notices[-1])
        self.assertIs(session.cursor_overlay, fake)

    def test_cursor_overlay_flag_overrides_env_disable(self):
        session, notices, mocked, _ = self._resolve(
            _cursor_args(cursor_overlay=True),
            env_updates={"OPENSKYDIVE_CURSOR_OVERLAY": "0"})
        kwargs = mocked.call_args.kwargs
        self.assertTrue(kwargs["enabled"])
        self.assertIn("env", kwargs)
        self.assertEqual(kwargs["env"]["OPENSKYDIVE_CURSOR_OVERLAY"], "1")

    def test_env_values_select_enabled_disabled_and_auto(self):
        # env=0 disables even without a flag
        _session, notices, mocked, _ = self._resolve(
            _cursor_args(display_backend="synthetic"),
            env_updates={"OPENSKYDIVE_CURSOR_OVERLAY": "0"})
        self.assertFalse(mocked.call_args.kwargs["enabled"])
        self.assertIn("disabled", notices[-1])

        # env=1 explicitly enables even on synthetic display
        _session, _notices, mocked, _ = self._resolve(
            _cursor_args(display_backend="synthetic"),
            env_updates={"OPENSKYDIVE_CURSOR_OVERLAY": "1"})
        self.assertTrue(mocked.call_args.kwargs["enabled"])

    def test_demo_and_synthetic_auto_default_disabled(self):
        for args in (_cursor_args(demo=True),
                     _cursor_args(display_backend="synthetic")):
            with self.subTest(args=args):
                _session, notices, mocked, _ = self._resolve(args)
                self.assertFalse(mocked.call_args.kwargs["enabled"])
                self.assertIn("disabled", notices[-1])

    def test_no_display_degrades_to_headless_with_notice(self):
        session, notices, mocked, _ = self._resolve(
            _cursor_args(display_backend="auto"),
            env_updates={"OPENSKYDIVE_CURSOR_OVERLAY": "auto"},
            env_remove=("DISPLAY", "WAYLAND_DISPLAY"),
            use_real_factory=True)
        self.assertIsNotNone(session.cursor_overlay)
        self.assertEqual(getattr(session.cursor_overlay, "name", ""), "headless")
        self.assertIn("no DISPLAY", session.cursor_overlay.note)
        self.assertIn("no DISPLAY", notices[-1])

    def test_wayland_degrades_to_headless_with_notice(self):
        session, notices, _mocked, _ = self._resolve(
            _cursor_args(display_backend="auto"),
            env_updates={"DISPLAY": ":99",
                         "WAYLAND_DISPLAY": "wayland-0",
                         "OPENSKYDIVE_CURSOR_OVERLAY": "auto"},
            use_real_factory=True)
        self.assertEqual(getattr(session.cursor_overlay, "name", ""), "headless")
        self.assertIn("Wayland", session.cursor_overlay.note)
        self.assertIn("Wayland", notices[-1])


class TestCliCursorLifecycle(unittest.TestCase):
    def _run_with_overlay(self, argv, fake=None, **patches):
        import contextlib
        fake = fake or FakeCursorOverlay()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                cli, "create_cursor_overlay", return_value=fake))
            for target, value in patches.items():
                stack.enter_context(mock.patch(target, value))
            with patch_env({"OPENSKYDIVE_NO_OPENCODE_AUTH": "1"}):
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), fake

    def test_single_instruction_flag_on_and_off_closes_overlay(self):
        code, out, _err, fake = self._run_with_overlay([
            "--display-backend", "synthetic", "--backend", "mock",
            "--cursor-overlay", "--instruction", "click at 42,77"])
        self.assertEqual(code, 0, out)
        self.assertIn("executed click", out)
        self.assertIn("(cursor overlay:", out)
        self.assertEqual(fake.closed, 1)
        # explicit --cursor-overlay enables even though display is synthetic
        from unittest.mock import patch as _p  # noqa: F401
        # factory kwargs not inspected here; _resolve tests cover selection.

        code2, out2, _err2, fake2 = self._run_with_overlay([
            "--display-backend", "synthetic", "--backend", "mock",
            "--no-cursor-overlay", "--instruction", "click at 42,77"])
        self.assertEqual(code2, 0, out2)
        self.assertEqual(fake2.closed, 1)

    def test_voice_stream_exit_path_closes_overlay(self):
        from types import SimpleNamespace as NS

        class FakeStream:
            pass

        with mock.patch.object(cli, "resolve_speech_stream",
                               return_value=(FakeStream(), "fake stream")), \
             mock.patch.object(cli, "_run_voice_stream",
                               return_value=([], NS(executed=["click"]))):
            code, out, err, fake = self._run_with_overlay([
                "--voice-stream", "--display-backend", "synthetic",
                "--backend", "mock"])
        self.assertEqual(code, 0, err)
        self.assertIn("voice stream: fake stream", out)
        self.assertEqual(fake.closed, 1)

    def test_voice_audio_stream_exit_path_closes_overlay_and_source(self):
        from types import SimpleNamespace as NS

        class FakeSource:
            def __init__(self):
                self.closed = False

            def start(self):
                return True

            def close(self):
                self.closed = True

        source = FakeSource()
        with mock.patch.object(cli, "resolve_audio_chunk_source",
                               return_value=(source, "fake audio")), \
             mock.patch.object(cli, "_run_voice_audio_stream",
                               return_value=[NS(executed=["click"])]):
            code, out, err, fake = self._run_with_overlay([
                "--voice-audio-stream", "--display-backend", "synthetic",
                "--backend", "mock"])
        self.assertEqual(code, 0, err)
        self.assertTrue(source.closed)
        self.assertEqual(fake.closed, 1)

    def test_repl_gui_web_gui_tk_and_interrupt_close_overlay(self):
        # REPL exit
        with mock.patch.object(sys, "stdin", SimpleNamespace(
                isatty=lambda: True)), \
             mock.patch("builtins.input", side_effect=["/quit"]):
            code, _out, err, fake = self._run_with_overlay([
                "--display-backend", "synthetic", "--backend", "mock"])
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.closed, 1)

        # GUI web exit
        import openskydive.webui as webui
        with mock.patch.object(webui, "run_web_gui", return_value=None):
            code, _out, err, fake = self._run_with_overlay([
                "--gui", "--gui-backend", "web",
                "--display-backend", "synthetic", "--backend", "mock"])
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.closed, 1)

        # GUI Tk exit
        import openskydive.gui as gui_mod
        with mock.patch.object(gui_mod, "run_gui", return_value=None):
            code, _out, err, fake = self._run_with_overlay([
                "--gui", "--gui-backend", "tk",
                "--display-backend", "synthetic", "--backend", "mock"])
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.closed, 1)

        # KeyboardInterrupt
        with mock.patch.object(cli, "_run_instruction",
                               side_effect=KeyboardInterrupt):
            code, _out, _err, fake = self._run_with_overlay([
                "--display-backend", "synthetic", "--backend", "mock",
                "--instruction", "click at 42,77"])
        self.assertEqual(code, 130)
        self.assertEqual(fake.closed, 1)

    def test_demo_disables_cursor_by_default_and_closes(self):
        code, out, err, fake = self._run_with_overlay(["--demo"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("DEMO OK", out)
        self.assertIn("disabled for demo", out)
        self.assertEqual(fake.closed, 1)


class TestCliLoggingInit(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        try:
            lu._context_var.set({})
        except Exception:
            pass
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-cursor-log-")
        self.tmp = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in (
            "OPENSKYDIVE_LOG_DIR", "OPENSKYDIVE_LOG_BODIES",
            "OPENSKYDIVE_NO_OPENCODE_AUTH", "HOME", "XDG_STATE_HOME",
            "DISPLAY", "WAYLAND_DISPLAY", "OPENSKYDIVE_CURSOR_OVERLAY")}
        for k in ("OPENSKYDIVE_LOG_DIR", "OPENSKYDIVE_LOG_BODIES",
                  "OPENSKYDIVE_CURSOR_OVERLAY"):
            os.environ.pop(k, None)
        os.environ["OPENSKYDIVE_NO_OPENCODE_AUTH"] = "1"

    def tearDown(self):
        try:
            lu.shutdown_logging()
        finally:
            try:
                lu._context_var.set({})
            except Exception:
                pass
            for k, v in self._saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            self._tmp.cleanup()

    def _records(self, log_dir):
        path = Path(log_dir) / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(
            encoding="utf-8").splitlines() if line.strip()]

    def test_logging_flags_startup_banner_notices_redaction_and_exit(self):
        log_dir = self.tmp / "logs"
        secret = "sk-abcdef1234567890abcdef"
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "--display-backend", "synthetic", "--backend", "mock",
            "--log-dir", str(log_dir), "--log-level", "DEBUG",
            "--no-log-bodies",
            "--instruction", f'type "{secret}"',
        ]
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        self.assertEqual(code, 0, err.getvalue())
        stdout = out.getvalue()
        self.assertIn("(logs:", stdout)
        self.assertIn("tail -f", stdout)
        self.assertIn(str(log_dir / "openskydive.log"), stdout)

        state = lu.get_logging_state()
        self.assertIsNotNone(state)
        self.assertTrue(state.enabled)
        self.assertEqual(Path(state.log_dir), log_dir)
        self.assertFalse(state.bodies)
        self.assertEqual(state.level, logging.DEBUG)

        raw = (log_dir / "events.jsonl").read_text(encoding="utf-8")
        text_log = (log_dir / "openskydive.log").read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn(secret, text_log)

        records = self._records(log_dir)
        startup = [r for r in records
                   if r.get("event") == "startup"
                   and r.get("type") == "lifecycle"]
        self.assertEqual(len(startup), 1)
        data = startup[0]["data"]
        self.assertEqual(data["version"], __version__)
        self.assertIn("python", data)
        self.assertTrue(data["argv"])
        self.assertFalse(data["log_bodies"])
        self.assertIn(str(log_dir), data["text_log"])

        notices = [r for r in records
                   if r.get("type") == "config" and r.get("event") == "notice"]
        self.assertTrue(any("provider:" in r["data"].get("notice", "")
                            for r in notices))
        cfg_recs = [r for r in records
                    if r.get("type") == "config"
                    and r.get("event") == "cli_config"]
        self.assertEqual(len(cfg_recs), 1)
        cfg = cfg_recs[0]["data"]
        self.assertEqual(cfg["mode"], "drive")
        self.assertEqual(cfg["provider"], "mock")
        self.assertIn("cursor", cfg)
        self.assertTrue(cfg["cursor_status"] is not None
                        or cfg["overlay"] is not None)

        exits = [r for r in records if r.get("event") == "exit"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["data"]["exit_code"], 0)

    def test_env_log_dir_and_log_level_flag(self):
        log_dir = self.tmp / "env-logs"
        os.environ["OPENSKYDIVE_LOG_DIR"] = str(log_dir)
        argv = [
            "--display-backend", "synthetic", "--backend", "mock",
            "--log-level", "WARNING",
            "--instruction", "click at 42,77",
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(argv)
        self.assertEqual(code, 0)
        state = lu.get_logging_state()
        self.assertIsNotNone(state)
        self.assertTrue(state.enabled)
        self.assertEqual(Path(state.log_dir), log_dir)
        self.assertEqual(state.level, logging.WARNING)
        # INFO startup records are filtered at WARNING level.
        records = self._records(log_dir)
        self.assertFalse(any(r.get("event") == "startup" for r in records))

    def test_under_unittest_default_does_not_create_home_logs(self):
        home = self.tmp / "home"
        state_home = self.tmp / "state"
        os.environ["HOME"] = str(home)
        os.environ["XDG_STATE_HOME"] = str(state_home)
        os.environ.pop("OPENSKYDIVE_LOG_DIR", None)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main([
                "--display-backend", "synthetic", "--backend", "mock",
                "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertNotIn("(logs:", out.getvalue())
        self.assertFalse((state_home / "openskydive" / "logs").exists())
        self.assertFalse((home / ".local" / "state" / "openskydive"
                          / "logs").exists())
        self.assertIsNone(lu.get_logging_state())


if __name__ == "__main__":
    unittest.main()
