import os
import time
import unittest

from openskydive.keywatch import KeyWatcher
from openskydive.session import EscEscDetector


class StubSession:
    def __init__(self):
        self.detector = EscEscDetector(window=2.0)
        self.keys = []
        self.stopped = False

    def handle_key(self, key):
        self.keys.append(key)
        if self.detector.feed(key):
            self.stop()
            return True
        return False

    def stop(self):
        self.stopped = True


class TestKeyWatcher(unittest.TestCase):
    def test_typed_lines_go_to_inbox(self):
        import queue
        stub = StubSession()
        inbox = queue.Queue()
        r_fd, w_fd = os.pipe()
        watcher = KeyWatcher(stub, fd=r_fd, inbox=inbox)
        watcher.start_watching()
        try:
            os.write(w_fd, b"click at 42,77\n")
            os.write(w_fd, b"abc\x7fd\n")  # backspace edits abc -> abd
            self.assertEqual(inbox.get(timeout=3), "click at 42,77")
            self.assertEqual(inbox.get(timeout=3), "abd")
        finally:
            watcher.stop_watching()
            os.close(r_fd)
            os.close(w_fd)

    def test_esc_esc_through_pipe_stops_session(self):
        stub = StubSession()
        r_fd, w_fd = os.pipe()
        watcher = KeyWatcher(stub, fd=r_fd)
        watcher.start_watching()
        try:
            os.write(w_fd, b"x")  # ordinary key: ignored
            time.sleep(0.15)
            self.assertFalse(stub.stopped)
            os.write(w_fd, b"\x1b")
            time.sleep(0.15)
            self.assertFalse(stub.stopped)  # one Esc is not a double-tap
            os.write(w_fd, b"\x1b")
            deadline = time.time() + 2.0
            while time.time() < deadline and not stub.stopped:
                time.sleep(0.05)
            self.assertTrue(stub.stopped)
            self.assertEqual(stub.keys, ["Escape", "Escape"])
        finally:
            watcher.stop_watching()
            os.close(r_fd)
            os.close(w_fd)


class TestKeyWatcherStatusAndTags(unittest.TestCase):
    def test_handle_key_source_and_agent_tag_suppression(self):
        from openskydive.stop import EVENT_TAG, STOP_REASON

        class KwSession:
            def __init__(self):
                self.calls = []
                self.stopped = False
            def handle_key(self, key, source="", tag=0):
                self.calls.append((key, source, tag))
                return False
            def stop(self):
                self.stopped = True

        s = KwSession()
        w = KeyWatcher(s, fd=-1, source="tty-test")
        self.assertFalse(w.handle_key("Escape", tag=EVENT_TAG))
        self.assertEqual(s.calls, [])
        self.assertFalse(w.handle_key("Escape"))
        self.assertFalse(s.stopped)
        self.assertTrue(w.handle_key("Escape", source="tty-test"))
        self.assertTrue(s.stopped)
        self.assertEqual(w.reason, STOP_REASON)
        self.assertEqual(w.stop_source, "tty-test")
        self.assertEqual(s.calls[0], ("Escape", "tty-test", 0))
        self.assertEqual(s.stop_reason, STOP_REASON)

    def test_ctrl_c_stops_with_reason(self):
        stub = StubSession()
        r_fd, w_fd = os.pipe()
        watcher = KeyWatcher(stub, fd=r_fd, source="tty")
        watcher.start_watching()
        try:
            os.write(w_fd, b"\x03")
            deadline = time.time() + 2.0
            while time.time() < deadline and not stub.stopped:
                time.sleep(0.02)
            self.assertTrue(stub.stopped)
            self.assertEqual(watcher.reason, "Ctrl-C")
            self.assertEqual(watcher.stop_source, "tty")
        finally:
            watcher.stop_watching()
            os.close(r_fd)
            os.close(w_fd)

    def test_eof_exposes_status(self):
        r_fd, w_fd = os.pipe()
        watcher = KeyWatcher(StubSession(), fd=r_fd)
        try:
            self.assertTrue(watcher.start_watching())
            self.assertIsNone(watcher.last_error)
            os.close(w_fd)
            w_fd = None
            deadline = time.time() + 2.0
            while time.time() < deadline and not watcher.eof:
                time.sleep(0.02)
            self.assertTrue(watcher.eof)
            self.assertFalse(watcher.running)
        finally:
            watcher.stop_watching()
            os.close(r_fd)
            if w_fd is not None:
                os.close(w_fd)

    def test_stop_watching_before_start_is_safe(self):
        r_fd, w_fd = os.pipe()
        try:
            watcher = KeyWatcher(StubSession(), fd=r_fd)
            watcher.stop_watching()  # must not raise RuntimeError
        finally:
            os.close(r_fd)
            os.close(w_fd)


if __name__ == "__main__":
    unittest.main()
