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


class TestWlVirtualCleanup(unittest.TestCase):
    @staticmethod
    def _fake_client():
        import threading, time
        from openskydive.wlvirtual import WlVirtualKeyboardClient
        client = object.__new__(WlVirtualKeyboardClient)
        client._lock = threading.RLock()
        client._sock = object()
        client._vk_id = 5
        client._t0 = time.monotonic()
        client._held_keys = []
        client._held_mods = 0
        client.last_cleanup_errors = []
        client._ensure_connected = lambda: None
        client.sent = []
        return client

    @staticmethod
    def _decode_send(obj, opcode, args):
        import struct
        if opcode == 1:  # key event: time, code, state
            _t, code, state = struct.unpack("<III", args[:12])
            return ("key", code, bool(state))
        if opcode == 2:  # modifiers: mask, ...
            mask = struct.unpack("<I", args[:4])[0]
            return ("mods", mask)
        return ("other", opcode)

    def test_press_key_cleanup_on_exception(self):
        import openskydive.wlvirtual as wl
        from unittest.mock import patch
        client = self._fake_client()
        events = []
        def fake_send(obj, opcode, args=b"", fds=None):
            info = self._decode_send(obj, opcode, args)
            events.append(info)
            client.sent.append(info)
        client._send = fake_send
        with patch.object(wl.time, "sleep", side_effect=OSError("wake failed")):
            with self.assertRaises(OSError):
                client.press_key(("ctrl", "c"))
        self.assertIn(("key", 29, True), events)    # ctrl down
        self.assertIn(("key", 46, True), events)    # c down
        self.assertIn(("key", 46, False), events)   # main released
        self.assertIn(("key", 29, False), events)   # ctrl released
        self.assertIn(("mods", 0), events)
        self.assertEqual(client.held_keys, [])
        self.assertEqual(client._held_mods, 0)

    def test_type_text_cleanup_on_exception(self):
        import openskydive.wlvirtual as wl
        client = self._fake_client()
        events = []
        def fake_send(obj, opcode, args=b"", fds=None):
            info = self._decode_send(obj, opcode, args)
            events.append(info)
            if info == ("key", 30, True):  # 'a' press fails after sending
                raise OSError("send failed")
        client._send = fake_send
        with self.assertRaises(OSError):
            client.type_text("A")
        self.assertIn(("mods", 1), events)
        self.assertIn(("key", 42, True), events)    # left shift down
        self.assertIn(("key", 42, False), events)   # shift released
        self.assertIn(("mods", 0), events)
        self.assertEqual(client.last_cleanup_errors, [])

    def test_key_down_tracks_and_release_all_idempotent(self):
        client = self._fake_client()
        events = []
        def fake_send(obj, opcode, args=b"", fds=None):
            info = self._decode_send(obj, opcode, args)
            events.append(info)
            client.sent.append(info)
        client._send = fake_send
        client._roundtrip = lambda: None
        client.key_down(29, modifiers=4)
        self.assertEqual(client.held_keys, [29])
        self.assertEqual(client._held_mods, 4)
        released = client.release_all()
        self.assertEqual(released, [("key", 29), ("mods", 4)])
        self.assertIn(("key", 29, False), events)
        self.assertIn(("mods", 0), events)
        n = len(events)
        self.assertEqual(client.release_all(), [])
        self.assertEqual(client.let_go(), [])
        self.assertEqual(len(events), n)
        self.assertEqual(client.held_keys, [])
        self.assertEqual(client._held_mods, 0)

    def test_key_down_failure_cleans_up(self):
        client = self._fake_client()
        events = []
        def fake_send(obj, opcode, args=b"", fds=None):
            info = self._decode_send(obj, opcode, args)
            events.append(info)
        client._send = fake_send
        def boom():
            raise OSError("sync failed")
        client._roundtrip = boom
        with self.assertRaises(OSError):
            client.key_down(29, modifiers=4)
        self.assertIn(("key", 29, False), events)
        self.assertIn(("mods", 0), events)
        self.assertEqual(client.held_keys, [])
        self.assertEqual(client._held_mods, 0)

    def test_release_all_without_keys_is_noop(self):
        client = self._fake_client()
        client._sock = None
        client._send = lambda *a, **k: self.fail("must not send")
        self.assertEqual(client.release_all(), [])


if __name__ == "__main__":
    unittest.main()
