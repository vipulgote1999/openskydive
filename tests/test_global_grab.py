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
