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


    def test_parse_output_name_and_mode_events(self):
        import struct
        from openskydive.wlpointer import WlVirtualPointerClient, select_output
        from openskydive.wlvirtual import _wstring
        client = object.__new__(WlVirtualPointerClient)
        client._reg_id = -1
        client._cb_id = -1
        client._output_id = 41
        client._outputs = {41: [None, (1280, 720)], 42: [None, (1280, 720)]}
        client._extent = (1280, 720)
        client._display_error = None
        client._globals = {}
        # Mode event on the NON-selected output: stored, extent unchanged
        client._parse(42, 1, struct.pack("<Iiii", 0, 1920, 1080, 60000))
        self.assertEqual(client._outputs[42][1], (1920, 1080))
        self.assertEqual(client._extent, (1280, 720))
        # Name event (wl_output v4) records the output name
        client._parse(42, 2, _wstring("HDMI-A-1"))
        self.assertEqual(client._outputs[42][0], "HDMI-A-1")
        # Mode event on the SELECTED output updates the extent
        client._parse(41, 1, struct.pack("<Iiii", 0, 800, 600, 60000))
        self.assertEqual(client._extent, (800, 600))
        self.assertEqual(select_output(client._outputs, "HDMI-A-1"), 42)
        self.assertEqual(select_output(client._outputs, "DP-9"), 41)


if __name__ == "__main__":
    unittest.main()
