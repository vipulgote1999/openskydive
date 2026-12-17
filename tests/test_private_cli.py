import os
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch


class TestPrivateCliTargets(unittest.TestCase):
    def test_x11_private_candidates_builds_bound_candidates(self):
        import openskydive.cli as cli
        import openskydive.privacy as privacy

        class FakeProbe:
            def __init__(self, *a, **k):
                pass
            def start_time(self, pid):
                return 100 + int(pid)
            def comm(self, pid):
                return "gnome-calculator"
            def exe_path(self, pid):
                return "/usr/bin/gnome-calculator"
            def names(self, pid):
                return ["gnome-calculator"]

        results = [
            CompletedProcess(["xdotool"], 0, "1234\n", ""),
            CompletedProcess(
                ["xprop"], 0,
                '_NET_WM_PID(CARDINAL) = 42\n'
                'WM_CLASS(STRING) = "gnome-calculator", "Gnome-calculator"\n',
                ""),
        ]
        with patch.dict(os.environ, {"DISPLAY": ":0"}):
            with patch("subprocess.run", side_effect=results), \
                 patch.object(privacy, "ProcessProbe", FakeProbe):
                cands = cli._x11_private_candidates()
        self.assertEqual(len(cands), 1)
        c = cands[0]
        self.assertEqual(c.pid, 42)
        self.assertEqual(c.window_id, 1234)
        self.assertEqual(c.start_time, 142)
        self.assertIn("Calculator", c.names)

    def test_resolve_private_binding_uses_resolve_target(self):
        import openskydive.cli as cli
        from openskydive.privacy import TargetCandidate
        cand = TargetCandidate(pid=7, name="gnome-calculator",
                               start_time=70, window_id=99,
                               names=["gnome-calculator", "Calculator"])
        with patch.dict(os.environ, {"DISPLAY": ":0"}), \
             patch.object(cli, "_x11_private_candidates", return_value=[cand]):
            b = cli._resolve_private_binding("Calculator")
        self.assertEqual((b.pid, b.window_id, b.start_time), (7, 99, 70))
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                cli._resolve_private_binding("Calculator")


if __name__ == "__main__":
    unittest.main()
