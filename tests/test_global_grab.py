import os
import unittest

from openskydive.globalkey import GlobalGrabWatcher, parse_xevent, start_global_watcher


class StubSession:
    def __init__(self):
        self.keys = []

    def handle_key(self, key):
        self.keys.append(key)
        return False


class TestParseXevent(unittest.TestCase):
    def test_keypress_escape_layout(self):
        raw = bytearray(192)
        raw[0:4] = (2).to_bytes(4, "little", signed=True)   # KeyPress
        raw[84] = 9                                          # Escape keycode
        self.assertEqual(parse_xevent(bytes(raw)), (2, 9))

    def test_release_layout(self):
        raw = bytearray(192)
        raw[0:4] = (3).to_bytes(4, "little", signed=True)   # KeyRelease
        raw[84] = 38                                         # 'a'
        self.assertEqual(parse_xevent(bytes(raw)), (3, 38))


class TestToggleWatcher(unittest.TestCase):
    def test_toggle_watcher_press_calls_session_toggle(self):
        from openskydive.globalkey import (
            GlobalGrabWatcher, TOGGLE_KEYSYM, TOGGLE_MODIFIERS,
            start_toggle_watcher,
        )

        class ToggleSession(StubSession):
            def __init__(self):
                super().__init__()
                self.toggles = 0

            def toggle(self):
                self.toggles += 1

        s = ToggleSession()
        w = GlobalGrabWatcher(s, keysym=TOGGLE_KEYSYM, modifiers=TOGGLE_MODIFIERS)
        self.assertEqual(w._keysym, TOGGLE_KEYSYM)
        w._on_press()
        self.assertEqual(s.toggles, 1)
        self.assertEqual(s.keys, [])  # toggle path must not feed Esc handler
        # Escape default still feeds handle_key("Escape").
        s2 = StubSession()
        GlobalGrabWatcher(s2)._on_press()
        self.assertEqual(s2.keys, ["Escape"])
        # Factory exists and degrades to None without DISPLAY.
        saved = os.environ.pop("DISPLAY", None)
        try:
            self.assertIsNone(start_toggle_watcher(ToggleSession()))
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


class TestGlobalGrabDegradation(unittest.TestCase):
    def test_escape_grab_uses_concrete_masks_not_anymodifier(self):
        # Live :99 bug: XGrabKey(AnyModifier) failed atomically with
        # BadAccess because metacity already owned Alt+Escape, so the
        # watcher reported started but captured nothing. Escape must
        # grab concrete lock-state masks individually.
        from openskydive.globalkey import (
            GlobalGrabWatcher, _ANY_MODIFIER, _grab_masks_for,
        )

        masks = _grab_masks_for(_ANY_MODIFIER)
        self.assertEqual(masks, (0, 2, 16, 18))
        self.assertNotIn(_ANY_MODIFIER, masks)
        self.assertEqual(_grab_masks_for(1 << 2), (1 << 2,))
        self.assertEqual(GlobalGrabWatcher(StubSession())._grab_masks,
                         (0, 2, 16, 18))

    def test_no_display_degrades_gracefully(self):
        saved = os.environ.pop("DISPLAY", None)
        try:
            watcher = GlobalGrabWatcher(StubSession())
            self.assertFalse(watcher.start_watching())
            self.assertIn("DISPLAY", watcher.error)
            self.assertIsNone(start_global_watcher(StubSession()))
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


class ListenStubSession:
    def __init__(self):
        self.listening_active = False
        self.starts = 0
        self.stops = 0

    def start_listening(self):
        self.starts += 1
        self.listening_active = True

    def stop_listening(self):
        self.stops += 1
        self.listening_active = False


class TestListenToggleStateMachine(unittest.TestCase):
    def test_toggle_press_on_release_noop_press_off(self):
        from openskydive.globalkey import ListenToggleStateMachine

        now = [0.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, mode="toggle",
                                     clock=lambda: now[0])
        self.assertTrue(m.on_press())
        self.assertTrue(s.listening_active)
        self.assertEqual(s.starts, 1)
        # Release alone must not toggle back off.
        self.assertTrue(m.on_release())
        self.assertTrue(s.listening_active)
        now[0] += 1.0  # past repeat grace: this press is a real tap
        self.assertFalse(m.on_press())
        self.assertFalse(s.listening_active)
        self.assertEqual(s.stops, 1)
        m.on_release()
        now[0] += 1.0
        self.assertTrue(m.on_press())
        self.assertTrue(s.listening_active)

    def test_toggle_repeat_press_ignored_while_down(self):
        from openskydive.globalkey import ListenToggleStateMachine

        now = [0.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, clock=lambda: now[0])
        m.on_press()
        m.on_press()  # auto-repeat: still held, must not flip off
        m.on_press()
        self.assertTrue(s.listening_active)
        self.assertEqual((s.starts, s.stops), (1, 0))
        m.on_release()
        now[0] += 1.0
        m.on_press()
        self.assertFalse(s.listening_active)

    def test_toggle_follows_session_active_as_source_of_truth(self):
        from openskydive.globalkey import ListenToggleStateMachine

        s = ListenStubSession()
        s.listening_active = True  # e.g. started before watcher existed
        m = ListenToggleStateMachine(s, mode="toggle")
        self.assertFalse(m.on_press())
        self.assertFalse(s.listening_active)
        self.assertEqual(s.stops, 1)

    def test_ptt_press_on_release_off_repeat_ignored(self):
        from openskydive.globalkey import ListenToggleStateMachine

        now = [0.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, mode="ptt",
                                     clock=lambda: now[0])
        # Stray release with no press is ignored.
        self.assertFalse(m.on_release())
        self.assertEqual((s.starts, s.stops), (0, 0))
        self.assertTrue(m.on_press())
        m.on_press()  # auto-repeat while held: ignored
        m.on_press()
        self.assertTrue(s.listening_active)
        self.assertEqual((s.starts, s.stops), (1, 0))
        m.on_release()  # deferred stop (repeat grace)
        now[0] += 1.0
        self.assertFalse(m.tick())
        self.assertFalse(s.listening_active)
        # Second stray release does not stop again.
        self.assertFalse(m.on_release())
        self.assertEqual(s.stops, 1)

    def test_ptt_autorepeat_pair_does_not_flicker(self):
        # X auto-repeat emits release+press pairs while held (live
        # :0 bug: listening toggled ~1x/s). A press inside the
        # repeat grace after a release must be treated as the same
        # hold; the stop only applies once grace expires via tick().
        from openskydive.globalkey import ListenToggleStateMachine

        now = [100.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, mode="ptt",
                                     clock=lambda: now[0])
        self.assertTrue(m.on_press())
        now[0] += 1.0          # held ~1s, auto-repeat fires
        m.on_release()         # synthetic release of the repeat pair
        self.assertTrue(s.listening_active)   # deferred, not stopped
        now[0] += 0.01
        m.on_press()           # synthetic repeat press within grace
        now[0] += 1.0
        m.tick()               # grace was cancelled by the press
        self.assertTrue(s.listening_active)
        self.assertEqual(s.stops, 0)
        m.on_release()         # real release
        now[0] += 0.1
        m.tick()               # still within grace
        self.assertTrue(s.listening_active)
        now[0] += 0.3
        m.tick()               # grace expired -> stop applies
        self.assertFalse(s.listening_active)
        self.assertEqual(s.stops, 1)

    def test_toggle_autorepeat_pair_does_not_flip(self):
        from openskydive.globalkey import ListenToggleStateMachine

        now = [200.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, mode="toggle",
                                     clock=lambda: now[0])
        m.on_press()
        now[0] += 1.0
        m.on_release()         # auto-repeat pair…
        now[0] += 0.01
        m.on_press()           # …must not flip toggle back off
        self.assertTrue(s.listening_active)
        self.assertEqual((s.starts, s.stops), (1, 0))
        now[0] += 1.0
        m.on_release()
        now[0] += 0.5          # past grace: a real new tap
        m.on_press()
        self.assertFalse(s.listening_active)

    def test_bad_mode_rejected(self):
        from openskydive.globalkey import ListenToggleStateMachine

        with self.assertRaises(ValueError):
            ListenToggleStateMachine(ListenStubSession(), mode="hold")

    def test_callbacks_without_session(self):
        from openskydive.globalkey import ListenToggleStateMachine

        calls = []
        now = [0.0]
        m = ListenToggleStateMachine(
            mode="ptt", clock=lambda: now[0],
            on_start=lambda: calls.append("on"),
            on_stop=lambda: calls.append("off"))
        m.on_press(); m.on_press(); m.on_release()
        now[0] += 1.0
        m.tick()
        self.assertEqual(calls, ["on", "off"])
        self.assertFalse(m.active)


class TestListenWatcher(unittest.TestCase):
    def test_ctrl_space_constants(self):
        from openskydive.globalkey import LISTEN_KEYSYM, LISTEN_MODIFIERS

        self.assertEqual(LISTEN_KEYSYM, 0x20)   # XK_space
        self.assertEqual(LISTEN_MODIFIERS, 1 << 2)  # ControlMask

    def test_listen_watcher_routes_press_and_release_to_machine(self):
        from openskydive.globalkey import (
            GRAB_MODE_ASYNC, LISTEN_KEYSYM, LISTEN_MODIFIERS,
            GlobalGrabWatcher, ListenToggleStateMachine,
        )

        now = [0.0]
        s = ListenStubSession()
        m = ListenToggleStateMachine(s, mode="ptt",
                                     clock=lambda: now[0])
        w = GlobalGrabWatcher(
            s, keysym=LISTEN_KEYSYM, modifiers=LISTEN_MODIFIERS,
            on_press=m.on_press, on_release=m.on_release,
            grab_mode=GRAB_MODE_ASYNC, state_machine=m)
        self.assertEqual(w.grab_mode, GRAB_MODE_ASYNC)
        w._on_press()
        self.assertTrue(s.listening_active)
        w._on_release()
        now[0] += 1.0
        m.tick()  # deferred PTT stop after repeat grace
        self.assertFalse(s.listening_active)
        # Existing Escape/toggle watchers keep the proven Sync grab.
        self.assertEqual(GlobalGrabWatcher(s).grab_mode, 1)

    def test_start_listen_watcher_degrades_without_display(self):
        from openskydive.globalkey import start_listen_watcher

        saved = os.environ.pop("DISPLAY", None)
        try:
            self.assertIsNone(start_listen_watcher(ListenStubSession()))
            self.assertIsNone(
                start_listen_watcher(ListenStubSession(), mode="ptt"))
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


if __name__ == "__main__":
    unittest.main()
