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


if __name__ == "__main__":
    unittest.main()
