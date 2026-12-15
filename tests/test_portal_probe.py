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


if __name__ == "__main__":
    unittest.main()
