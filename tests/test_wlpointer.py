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


class TestWlPointerCleanup(unittest.TestCase):
    @staticmethod
    def _fake_client(events=None):
        import threading, time
        from openskydive.wlpointer import WlVirtualPointerClient
        client = object.__new__(WlVirtualPointerClient)
        client._lock = threading.RLock()
        client._sock = object()
        client._ptr_id = 7
        client._pos = (100, 100)
        client._extent = (1280, 720)
        client._t0 = time.monotonic()
        client._held_buttons = []
        client.last_cleanup_errors = []
        client._ensure_connected = lambda: None
        events = events if events is not None else []
        client.events = events
        def fake_send(obj, opcode, args=b""):
            if opcode == 2:
                import struct
                _t, button, state = struct.unpack("<III", args[:12])
                events.append(("button", button, bool(state)))
            else:
                events.append(("op", opcode))
        client._send = fake_send
        return client

    def test_drag_exception_releases_button(self):
        from unittest.mock import patch
        import openskydive.wlpointer as wlp
        client = self._fake_client()
        calls = {"n": 0}
        def motion(x, y):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("motion failed")
        client._motion_to_locked = motion
        with patch.object(wlp.time, "sleep", lambda s: None):
            with self.assertRaises(OSError):
                client.drag(100, 100, 220, 180)
        buttons = [e for e in client.events if e[0] == "button"]
        self.assertEqual(buttons[0], ("button", 272, True))
        self.assertEqual(buttons[-1], ("button", 272, False))
        self.assertEqual(client.held_buttons, [])
        self.assertEqual(client.release_all(), [])

    def test_release_all_idempotent_and_safe(self):
        client = self._fake_client()
        client._held_buttons = [272, 273]
        released = client.release_all()
        self.assertEqual(released, [("button", 273), ("button", 272)])
        self.assertEqual([e for e in client.events if e[0] == "button"],
                         [("button", 273, False), ("button", 272, False)])
        n = len(client.events)
        self.assertEqual(client.release_all(), [])
        self.assertEqual(client.let_go(), [])
        self.assertEqual(len(client.events), n)
        # failing send still clears held state and never raises
        client._held_buttons = [272]
        client._send = lambda *a, **k: (_ for _ in ()).throw(OSError("gone"))
        self.assertEqual(client.release_all(), [("button", 272)])
        self.assertEqual(client.held_buttons, [])
        self.assertEqual(len(client.last_cleanup_errors), 1)
        self.assertEqual(client.release_all(), [])

    def test_close_releases_held_button_before_socket_close(self):
        client = self._fake_client()
        closed = []
        client._sock = type("Sock", (), {"close": lambda self: closed.append(True)})()
        client._held_buttons = [272]
        client.close()
        self.assertIn(("button", 272, False), client.events)
        self.assertEqual(closed, [True])
        self.assertEqual(client.held_buttons, [])


if __name__ == "__main__":
    unittest.main()
