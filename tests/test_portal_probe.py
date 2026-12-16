import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "portal_probe",
    Path(__file__).resolve().parent.parent / "scripts" / "portal_probe.py")
portal_probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(portal_probe)


class TestPortalProbeParsing(unittest.TestCase):
    def test_extract_handle_from_gdbus_output(self):
        out = "(/org/freedesktop/portal/desktop/request/1_0,)"
        self.assertEqual(portal_probe.extract_handle(out),
                         "/org/freedesktop/portal/desktop/request/1_0")

    def test_extract_handle_none_on_error(self):
        self.assertIsNone(portal_probe.extract_handle(
            "Error: GDBus.Error:org.freedesktop.DBus.Error.UnknownMethod: "
            "No such interface"))
        self.assertIsNone(portal_probe.extract_handle(""))


    def test_parse_response_code(self):
        self.assertEqual(portal_probe.parse_response_code("(uint32 0, @a{sv} {})"), 0)
        self.assertEqual(portal_probe.parse_response_code("(uint32 1, @a{sv} {})"), 1)
        self.assertIsNone(portal_probe.parse_response_code("Error: something"))


    def test_extract_stream_node(self):
        out = ("(uint32 0, {'streams': <[(uint32 31, "
               "{'position': <(0, 0)>, 'size': <(1280, 720)>})]>, "
               "'persist_mode': <uint32 0>})")
        self.assertEqual(portal_probe.extract_stream_node(out), 31)
        self.assertIsNone(
            portal_probe.extract_stream_node("(uint32 1, @a{sv} {})"))

    def test_extract_stream_info_includes_source_type(self):
        screen = ("(uint32 0, {'streams': <[(uint32 31, "
                  "{'source_type': <uint32 1>})]>})")
        window = ("(uint32 0, {'streams': <[(uint32 41, "
                  "{'source_type': <uint32 2>})]>})")
        info = portal_probe.extract_stream_info(screen)
        self.assertEqual((info.node_id, info.source_type), (31, 1))
        self.assertEqual(portal_probe.extract_stream_info(window),
                         (41, 2))
        self.assertEqual(portal_probe.extract_stream_info(""),
                         (None, None))

    def test_gst_capture_argv(self):
        argv = portal_probe.gst_capture_argv(31, "/tmp/frame.png", timeout=9)
        self.assertIn("pipewiresrc", argv)
        self.assertIn("path=31", argv)
        self.assertIn("pngenc", argv)
        self.assertIn("location=/tmp/frame.png", argv)
        self.assertEqual(argv[:4], ["timeout", "-s", "INT", "9"])


if __name__ == "__main__":
    unittest.main()
