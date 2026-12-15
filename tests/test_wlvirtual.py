import os
import unittest
from unittest.mock import patch

from openskydive.frames import BackendUnavailable
from openskydive.wlvirtual import WlVirtualKeyboardClient


class TestWlVirtualGating(unittest.TestCase):
    def test_requires_wayland_display(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                WlVirtualKeyboardClient()

    def test_missing_socket_fails_fast(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {"WAYLAND_DISPLAY": "wayland-openskydive-nonexistent",
                   "XDG_RUNTIME_DIR": d}
            with patch.dict(os.environ, env):
                with self.assertRaises(BackendUnavailable):
                    WlVirtualKeyboardClient()

    def test_key_plan_parsing_without_connection(self):
        plan = WlVirtualKeyboardClient._key_plan
        mods, code, shift = plan(("ctrl", "c"))
        self.assertEqual(mods, [(29, 4)])
        self.assertEqual(code, EVDEV_C := 46)  # 'c' evdev code
        self.assertFalse(shift)
        _mods, code, shift = plan(("Return",))
        self.assertEqual(code, 28)
        self.assertFalse(shift)
        _mods, code, shift = plan(("A",))
        self.assertTrue(shift)
        with self.assertRaises(ValueError):
            plan(("hyperkey",))
        with self.assertRaises(ValueError):
            plan(("NoSuchKey",))

    def test_wayland_backend_falls_back_to_wlvirtual(self):
        import tempfile
        from openskydive.input_backends import WaylandInputBackend
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": d, "WAYLAND_DISPLAY": "wayland-test"}
            with patch.dict(os.environ, env):
                backend = WaylandInputBackend()
                self.assertEqual(backend.tool, "wlvirtual")


if __name__ == "__main__":
    unittest.main()
