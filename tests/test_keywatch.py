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


if __name__ == "__main__":
    unittest.main()
