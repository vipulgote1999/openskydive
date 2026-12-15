import os
import unittest

from openskydive.actions import Action
from openskydive.frames import BackendUnavailable
from openskydive.input_backends import (
    ActionExecutor, SyntheticInputBackend, resolve_input_backend,
)


class TestInputBackends(unittest.TestCase):
    def test_synthetic_executor_and_cursor_speed(self):
        backend = SyntheticInputBackend()
        sleeps = []
        ex = ActionExecutor(backend, cursor_speed=2.0, sleep=sleeps.append)
        ex.execute(Action("click", {"x": 10, "y": 20}))
        ex.execute(Action("type", {"text": "hi"}))
        self.assertEqual([a.kind for a in backend.executed], ["click", "type"])
        self.assertEqual(backend.pointer, (10, 20))
        self.assertAlmostEqual(sleeps[0], 0.05 / 2.0)

    def test_cursor_speed_bounds(self):
        with self.assertRaises(ValueError):
            ActionExecutor(SyntheticInputBackend(), cursor_speed=99)

    def test_delete_file_synthetic_touches_nothing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "keep.txt")
            open(target, "w").write("keep")
            b = SyntheticInputBackend()
            b.delete_file(target)
            self.assertTrue(os.path.exists(target))  # recorded only, never deleted

    def test_x11_without_display_fails_clearly(self):
        saved = os.environ.pop("DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                resolve_input_backend("x11")
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_wayland_never_falls_through_to_x11(self):
        saved_w, saved_d = os.environ.pop("WAYLAND_DISPLAY", None), os.environ.get("DISPLAY")
        try:
            with self.assertRaises(BackendUnavailable) as cm:
                resolve_input_backend("wayland")
            self.assertIn("WAYLAND_DISPLAY", str(cm.exception))
        finally:
            if saved_w is not None:
                os.environ["WAYLAND_DISPLAY"] = saved_w

    def test_auto_without_display_is_synthetic(self):
        saved = {k: os.environ.pop(k, None) for k in ("DISPLAY", "WAYLAND_DISPLAY")}
        try:
            backend, _ = resolve_input_backend("auto")
            self.assertEqual(backend.name, "synthetic")
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
