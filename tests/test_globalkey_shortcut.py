"""Tests for the global Ctrl+Space listening shortcut integration.

Covers lock-state grab variants (NumLock/CapsLock), watcher -> session ->
cursor overlay notification, and the web UI immediate state broadcast when
the global watcher toggles listening without going through its controller.
"""
import unittest
from unittest import mock

from openskydive import webui
from openskydive.frames import SyntheticFrameSource
from openskydive.globalkey import (
    GlobalGrabWatcher,
    LISTEN_KEYSYM,
    LISTEN_MODIFIERS,
    TOGGLE_MODIFIERS,
    ListenToggleStateMachine,
    _ANY_MODIFIER,
    _LOCK_MASK,
    _grab_masks_for,
)
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.session import AgentSession, SessionConfig


class RecordingCursor:
    def __init__(self):
        self.calls = []

    def on_listening(self, active, level=None):
        self.calls.append((active, level))


def _make_session():
    session = AgentSession(
        SyntheticFrameSource(64, 64), SyntheticInputBackend(), MockProvider(),
        overlay=HeadlessOverlay(), config=SessionConfig(fps=50))
    cursor = RecordingCursor()
    session.cursor_overlay = cursor
    return session, cursor


def _drain(queue):
    messages = []
    while not queue.empty():
        messages.append(queue.get_nowait())
    return messages


class TestListenGrabMasks(unittest.TestCase):
    def test_explicit_modifiers_expand_capslock_and_numlock_variants(self):
        self.assertEqual(_grab_masks_for(LISTEN_MODIFIERS), (4, 6, 20, 22))
        self.assertEqual(_grab_masks_for(TOGGLE_MODIFIERS), (5, 7, 21, 23))
        self.assertNotIn(_ANY_MODIFIER, _grab_masks_for(LISTEN_MODIFIERS))

    def test_lock_bits_already_present_are_deduplicated(self):
        self.assertEqual(_grab_masks_for(_LOCK_MASK), (2, 18))


class TestGlobalWatcherListeningIntegration(unittest.TestCase):
    def test_global_toggle_updates_session_and_cursor_overlay(self):
        session, cursor = _make_session()
        now = [0.0]
        machine = ListenToggleStateMachine(
            session, mode="toggle", clock=lambda: now[0])
        watcher = GlobalGrabWatcher(
            session, keysym=LISTEN_KEYSYM, modifiers=LISTEN_MODIFIERS,
            on_press=machine.on_press, on_release=machine.on_release,
            state_machine=machine)
        self.assertEqual(watcher._grab_masks, (4, 6, 20, 22))

        watcher._on_press()
        self.assertTrue(session.listening_active)
        self.assertEqual(session.listening_level, 0.0)
        self.assertEqual(cursor.calls, [(True, 0.0)])

        watcher._on_release()
        now[0] += 1.0  # outside auto-repeat grace
        watcher._on_press()
        self.assertFalse(session.listening_active)
        self.assertIsNone(session.listening_level)
        self.assertEqual(cursor.calls[-1], (False, None))

    def test_listening_listener_fires_only_on_active_transitions(self):
        session, _cursor = _make_session()
        calls = []
        session.listening_listener = lambda active, level: calls.append(
            (active, level))
        session.start_listening(0.4)
        session._set_listening(0.8)  # level-only update, no new transition
        session.stop_listening()
        session.stop()  # already inactive
        session.start_listening()
        session.stop()
        self.assertEqual(calls, [
            (True, 0.4),
            (False, None),
            (True, 0.0),
            (False, None),
        ])

    def test_listening_listener_exception_is_ignored(self):
        session, _cursor = _make_session()

        def boom(_active, _level):
            raise RuntimeError("listener failure")

        session.listening_listener = boom
        session.start_listening()
        self.assertTrue(session.listening_active)
        session.stop_listening()
        self.assertFalse(session.listening_active)


class TestWebUiGlobalShortcutStateBroadcast(unittest.TestCase):
    def test_global_toggle_broadcasts_state_and_voice_status(self):
        session, cursor = _make_session()
        controller = webui.WebUiController(session)
        controller.listen_mode = "toggle"
        status = {
            "available": True, "backend": "hex", "mode": "auto",
            "label": "Hex · mic arecord", "recorder": "arecord",
            "hex": True, "whisper": True,
        }
        now = [0.0]
        machine = ListenToggleStateMachine(
            session, mode="toggle", clock=lambda: now[0])
        with mock.patch.object(webui, "voice_status", return_value=status):
            try:
                q = controller.subscribe()
                # Simulates the global watcher bypassing controller methods.
                machine.on_press()
                msgs = _drain(q)
                state_msgs = [m for m in msgs if m.get("type") == "state"]
                self.assertTrue(state_msgs)
                state = state_msgs[-1]["state"]
                self.assertTrue(state["listening"])
                self.assertTrue(state["listeningActive"])
                self.assertEqual(state["listeningLevel"], 0.0)
                self.assertEqual(state["listenMode"], "toggle")
                self.assertEqual(state["sttState"], "listening")
                self.assertEqual(cursor.calls, [(True, 0.0)])

                # Level-only cursor updates must not emit another state push.
                session._set_listening(0.5)
                self.assertEqual(_drain(q), [])

                machine.on_release()
                now[0] += 1.0
                machine.on_press()
                msgs = _drain(q)
                state_msgs = [m for m in msgs if m.get("type") == "state"]
                self.assertTrue(state_msgs)
                state = state_msgs[-1]["state"]
                self.assertFalse(state["listening"])
                self.assertFalse(state["listeningActive"])
                self.assertIsNone(state["listeningLevel"])
                self.assertEqual(state["sttState"], "idle")
                snapshot = controller.snapshot()["state"]
                self.assertFalse(snapshot["listeningActive"])
                self.assertFalse(snapshot["listening"])
                self.assertEqual(cursor.calls[-1], (False, None))
                controller.unsubscribe(q)
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
