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
        # Explicit shortcuts also include CapsLock/NumLock lock-state
        # variants so Ctrl+Space matches while NumLock or CapsLock is on.
        self.assertEqual(_grab_masks_for(1 << 2), (4, 6, 20, 22))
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
        self.assertEqual(w._grab_masks, (4, 6, 20, 22))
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


class TestGlobalGrabStatusAndTags(unittest.TestCase):
    def test_status_functions_without_display(self):
        import openskydive.globalkey as gk
        saved = os.environ.pop("DISPLAY", None)
        try:
            self.assertFalse(gk.stop_monitor_available())
            st = gk.stop_monitor_status()
            self.assertFalse(st.available)
            self.assertIn("DISPLAY", st.error)
            w = gk.GlobalGrabWatcher(StubSession())
            self.assertFalse(w.start_watching())
            self.assertIn("DISPLAY", w.error)
            self.assertEqual(w.last_error, w.error)
            self.assertFalse(gk.stop_monitor_available())
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_handle_key_ignores_agent_tag_and_forwards_source(self):
        from openskydive.stop import EVENT_TAG, STOP_REASON

        class KwSession:
            def __init__(self):
                self.calls = []
                self.stopped = False
            def handle_key(self, key, source="", tag=0):
                self.calls.append((key, source, tag))
                return False
            def stop(self):
                self.stopped = True

        s = KwSession()
        w = GlobalGrabWatcher(s, source="x11-test")
        self.assertFalse(w.handle_key("Escape", source="xtest",
                                      tag=EVENT_TAG))
        self.assertEqual(s.calls, [])
        self.assertFalse(w.handle_key("Escape"))
        self.assertEqual(s.calls[-1], ("Escape", "x11-test", 0))
        self.assertTrue(w.handle_key("Escape", source="x11-test"))
        self.assertTrue(s.stopped)
        self.assertEqual(w.reason, STOP_REASON)
        self.assertEqual(w.stop_source, "x11-test")
        self.assertEqual(s.stop_reason, STOP_REASON)
        self.assertEqual(s.stop_source, "x11-test")

    @staticmethod
    def _fake_x11(*, fail_masks=(), xinput2=1):
        import types
        state = types.SimpleNamespace(grabs=[], closed=False, handler=None)

        def xinitthreads():
            return 0
        def xsetErrorHandler(h):
            state.handler = h
            return h
        def xopendisplay(name):
            return 123
        def xdefaultrootwindow(dpy):
            return 1
        def xkeysymtokeycode(dpy, sym):
            return 9
        def xqueryextension(dpy, name, op, ev, err):
            return xinput2
        def xgrabkey(dpy, code, mask, root, owner, ptr, kb):
            state.grabs.append(mask)
        def xsync(dpy, discard):
            last = state.grabs[-1] if state.grabs else None
            if last in fail_masks and state.handler is not None:
                state.handler(None, None)
        def xungrabkey(*a):
            return None
        def xclosedisplay(dpy):
            state.closed = True

        fake = types.SimpleNamespace(
            state=state,
            XInitThreads=xinitthreads,
            XSetErrorHandler=xsetErrorHandler,
            XOpenDisplay=xopendisplay,
            XDefaultRootWindow=xdefaultrootwindow,
            XKeysymToKeycode=xkeysymtokeycode,
            XQueryExtension=xqueryextension,
            XGrabKey=xgrabkey,
            XSync=xsync,
            XUngrabKey=xungrabkey,
            XCloseDisplay=xclosedisplay,
        )
        # expose convenience properties used by tests
        fake.grabs = state.grabs
        fake.closed = state.closed
        return fake

    def test_listen_grab_covers_capslock_and_numlock_variants(self):
        from unittest.mock import patch
        import openskydive.globalkey as gk
        fake = self._fake_x11()
        saved = os.environ.get("DISPLAY")
        os.environ["DISPLAY"] = ":99"
        try:
            with patch.object(gk.ctypes, "CDLL", return_value=fake), \
                 patch.object(gk.GlobalGrabWatcher, "start", lambda self: None):
                w = gk.GlobalGrabWatcher(
                    ListenStubSession(), keysym=gk.LISTEN_KEYSYM,
                    modifiers=gk.LISTEN_MODIFIERS)
                self.assertEqual(w._grab_masks, (4, 6, 20, 22))
                self.assertTrue(w.start_watching())
                self.assertEqual(fake.grabs, [4, 6, 20, 22])
                self.assertEqual(w._grabbed_masks, (4, 6, 20, 22))
        finally:
            if saved is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = saved

    def test_grab_failure_reported_when_all_masks_fail(self):
        from unittest.mock import patch
        import openskydive.globalkey as gk
        fake = self._fake_x11(fail_masks={0, 2, 16, 18})
        saved = os.environ.get("DISPLAY")
        os.environ["DISPLAY"] = ":99"
        try:
            with patch.object(gk.ctypes, "CDLL", return_value=fake), \
                 patch.object(gk.GlobalGrabWatcher, "start", lambda self: None):
                w = gk.GlobalGrabWatcher(StubSession())
                self.assertFalse(w.start_watching())
                self.assertFalse(w.grab_ok)
                self.assertIn("XGrabKey failed", w.error)
                self.assertEqual(w.last_error, w.error)
                self.assertEqual(w.grab_failed_masks, (0, 2, 16, 18))
                self.assertTrue(fake.state.closed)
        finally:
            if saved is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = saved

    def test_partial_grab_failure_warns_and_plain_grab_runs(self):
        from unittest.mock import patch
        import openskydive.globalkey as gk
        fake = self._fake_x11(fail_masks={18})
        saved = os.environ.get("DISPLAY")
        os.environ["DISPLAY"] = ":99"
        try:
            with patch.object(gk.ctypes, "CDLL", return_value=fake), \
                 patch.object(gk.GlobalGrabWatcher, "start", lambda self: None):
                w = gk.GlobalGrabWatcher(StubSession())
                self.assertTrue(w.start_watching())
                self.assertTrue(w.grab_ok)
                self.assertIsNone(w.error)
                self.assertIn("modifier mask", w.warning)
                self.assertEqual(w.grab_failed_masks, (18,))
                self.assertEqual(w._grabbed_masks, (0, 2, 16))
                self.assertEqual(fake.grabs, [0, 2, 16, 18])
        finally:
            if saved is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = saved

    def test_missing_xinput2_surfaces_warning(self):
        from unittest.mock import patch
        import openskydive.globalkey as gk
        fake = self._fake_x11(xinput2=0)
        saved = os.environ.get("DISPLAY")
        os.environ["DISPLAY"] = ":99"
        try:
            with patch.object(gk.ctypes, "CDLL", return_value=fake), \
                 patch.object(gk.GlobalGrabWatcher, "start", lambda self: None):
                w = gk.GlobalGrabWatcher(StubSession())
                self.assertTrue(w.start_watching())
                self.assertIs(w.xinput2_available, False)
                self.assertTrue(w.warning)
                self.assertIn("XInput2", w.warning)
                self.assertTrue(w.warnings)
        finally:
            if saved is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = saved


if __name__ == "__main__":
    unittest.main()
