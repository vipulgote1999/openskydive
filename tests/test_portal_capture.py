import os
import unittest
from unittest.mock import patch

from openskydive.frames import BackendUnavailable, resolve_frame_source
from openskydive.portal import (
    PortalFrameSource, extract_stream_node, gst_capture_argv,
)


class TestPortalCaptureGating(unittest.TestCase):
    def test_requires_wayland_display(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                PortalFrameSource()

    def test_missing_tools_raise_clearly(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": d, "WAYLAND_DISPLAY": "wayland-test"}
            with patch.dict(os.environ, env):
                with self.assertRaises(BackendUnavailable):
                    PortalFrameSource()

    def test_resolve_portal_without_display_raises(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                resolve_frame_source("portal")

    def test_extract_stream_node_and_argv(self):
        out = ("(uint32 0, {'streams': <[(uint32 31, "
               "{'position': <(0, 0)>, 'size': <(1280, 720)>, "
               "'source_type': <uint32 1>})]>, 'persist_mode': <uint32 0>})")
        self.assertEqual(extract_stream_node(out), 31)
        self.assertIsNone(extract_stream_node("(uint32 1, @a{sv} {})"))
        argv = gst_capture_argv(31, "/tmp/frame.png", timeout=9)
        self.assertIn("pipewiresrc", argv)
        self.assertIn("path=31", argv)
        self.assertIn("pngenc", argv)
        self.assertIn("location=/tmp/frame.png", argv)
        self.assertEqual(argv[:4], ["timeout", "-s", "INT", "9"])


if __name__ == "__main__":
    unittest.main()
