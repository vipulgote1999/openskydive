import os
import unittest
from unittest.mock import patch

from openskydive.frames import BackendUnavailable
from openskydive.wlpointer import WlVirtualPointerClient


class TestWlPointerGating(unittest.TestCase):
    def test_requires_wayland_display(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                WlVirtualPointerClient()

    def test_missing_socket_fails_fast(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {"WAYLAND_DISPLAY": "wayland-openskydive-nonexistent",
                   "XDG_RUNTIME_DIR": d}
            with patch.dict(os.environ, env):
                with self.assertRaises(BackendUnavailable):
                    WlVirtualPointerClient()

    def test_backend_pointer_delegation_without_tools(self):
        import tempfile
        from openskydive.input_backends import WaylandInputBackend
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": d, "WAYLAND_DISPLAY": "wayland-test",
                   "XDG_RUNTIME_DIR": d}
            with patch.dict(os.environ, env):
                backend = WaylandInputBackend()
                self.assertEqual(backend.tool, "wlvirtual")
                # Lazy client construction surfaces the missing socket
                # as a clear BackendUnavailable (no hang, no crash).
                with self.assertRaises(BackendUnavailable):
                    backend.move(10, 10)


if __name__ == "__main__":
    unittest.main()
