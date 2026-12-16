import os
import unittest

from openskydive.actions import Action
from openskydive.frames import BackendUnavailable
from openskydive.input_backends import (
    ActionExecutor, SyntheticInputBackend, WaylandInputBackend,
    resolve_input_backend,
)


class TestInputBackends(unittest.TestCase):
    def test_synthetic_executor_and_cursor_speed(self):
        from openskydive.input_backends import _BASE_DELAY
        backend = SyntheticInputBackend()
        sleeps = []
        ex = ActionExecutor(backend, cursor_speed=2.0, sleep=sleeps.append)
        ex.execute(Action("click", {"x": 10, "y": 20}))
        ex.execute(Action("type", {"text": "hi"}))
        self.assertEqual([a.kind for a in backend.executed], ["click", "type"])
        self.assertEqual(backend.pointer, (10, 20))
        self.assertAlmostEqual(sleeps[0], _BASE_DELAY["click"] / 2.0)
        self.assertAlmostEqual(sleeps[1], _BASE_DELAY["type"] / 2.0)

    def test_executor_poll_preempts_pacing_sleep(self):
        # During-action steering (F3): with a poll callback, the pacing
        # sleep runs in chunks and ActionPreempted is raised as soon as
        # poll() fires — after the backend action already happened, so
        # most of the pacing delay is skipped.
        from openskydive.input_backends import ActionPreempted
        backend = SyntheticInputBackend()
        sleeps = []
        polls = {"n": 0}

        def poll():
            polls["n"] += 1
            return polls["n"] >= 1

        ex = ActionExecutor(backend, cursor_speed=1.0,
                            sleep=sleeps.append, poll=poll)
        with self.assertRaises(ActionPreempted):
            ex.execute(Action("click", {"x": 10, "y": 20}))
        self.assertEqual([a.kind for a in backend.executed], ["click"])
        self.assertLess(sum(sleeps), 0.02)  # full click delay is 0.02s

    def test_executor_without_poll_sleeps_full_delay_once(self):
        from openskydive.input_backends import _BASE_DELAY
        backend = SyntheticInputBackend()
        sleeps = []
        ex = ActionExecutor(backend, cursor_speed=1.0, sleep=sleeps.append)
        ex.execute(Action("click", {"x": 1, "y": 2}))
        self.assertEqual(sleeps, [_BASE_DELAY["click"]])

    def test_wait_action_has_no_pacing_sleep(self):
        sleeps = []
        ex = ActionExecutor(SyntheticInputBackend(), sleep=sleeps.append)
        delay = ex.execute(Action("wait", {"seconds": 2}))
        self.assertEqual(delay, 0.0)
        self.assertEqual(sleeps, [])

    def test_pacing_scales_with_cursor_speed(self):
        from openskydive.input_backends import _BASE_DELAY
        for kind, args in (("move", {"x": 1, "y": 2}),
                           ("type", {"text": "hi"}),
                           ("key", {"keys": ["Return"]})):
            for speed in (1.0, 4.0, 10.0):
                sleeps = []
                ex = ActionExecutor(SyntheticInputBackend(),
                                    cursor_speed=speed,
                                    sleep=sleeps.append)
                ex.execute(Action(kind, dict(args)))
                self.assertEqual(sleeps,
                                 [_BASE_DELAY[kind] / speed])

    def test_app_candidates_normalize_display_names(self):
        from openskydive.input_backends import _app_candidates
        self.assertEqual(_app_candidates("Google Chrome")[0], "google-chrome")
        self.assertEqual(_app_candidates("LibreOffice Calc")[0],
                         "libreoffice-calc")
        self.assertEqual(_app_candidates("code")[0], "code")
        self.assertEqual(_app_candidates("google-chrome.desktop")[0],
                         "google-chrome")
        self.assertEqual(_app_candidates("xed")[0], "org.x.editor")
        self.assertEqual(_app_candidates("Text Editor")[0], "org.x.editor")
        self.assertEqual(_app_candidates("Calculator")[0],
                         "org.gnome.Calculator")

    def test_x11_open_app_tries_candidates_until_success(self):
        import os, shutil
        from unittest.mock import patch
        import openskydive.input_backends as ib
        if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
            self.skipTest("needs DISPLAY + xdotool")
        backend = ib.X11InputBackend()
        tried = []

        def fake_run(argv, stdin_text=None, **kw):
            tried.append(argv[1])
            if len(tried) == 1:
                raise ib.BackendUnavailable("gtk-launch failed (2): no such app")

        with patch.object(ib, "_run", side_effect=fake_run):
            backend.open_app("Google Chrome")
        self.assertEqual(tried[0], "google-chrome")
        self.assertGreaterEqual(len(tried), 1)

    def test_run_timeout_becomes_backend_unavailable(self):
        # Cold app launches (LibreOffice) can exceed the tool timeout;
        # TimeoutExpired must surface as BackendUnavailable so the
        # session records action-failed instead of crashing.
        import subprocess as _sp
        from unittest.mock import patch
        import openskydive.input_backends as ib
        with patch.object(ib.subprocess, "run",
                          side_effect=_sp.TimeoutExpired(["x"], 30)):
            with self.assertRaises(ib.BackendUnavailable):
                ib._run(["gtk-launch", "libreoffice-calc"], timeout=30)

    def test_focus_new_window_activates_newest(self):
        # After gtk-launch the new window may stay behind others;
        # open_app polls visible windows and activates the newest.
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        activated = []
        sequences = [[], ["111"], ["111", "222"]]
        backend._visible_window_ids = lambda: sequences.pop(0) if sequences else ["111", "222"]
        backend._activate_window = activated.append
        import unittest.mock as _mock
        with _mock.patch("openskydive.input_backends.time.sleep", lambda s: None):
            ok = backend._focus_new_window({"111"})
        self.assertTrue(ok)
        self.assertEqual(activated, ["222"])

    def test_focus_new_window_gives_up_quietly(self):
        import openskydive.input_backends as ib
        from unittest.mock import patch as _p
        backend = object.__new__(ib.X11InputBackend)
        backend._visible_window_ids = lambda: []
        backend._activate_window = lambda wid: (_ for _ in ()).throw(AssertionError("must not activate"))
        with _p("openskydive.input_backends.time.sleep", lambda s: None):
            self.assertFalse(backend._focus_new_window(set()))

    def test_gtk_launch_timeout_counts_as_started(self):
        # Cold LibreOffice launch exceeds the tool timeout after the
        # app process spawned; that is "started", not failure —
        # focus polling then waits for its window.
        from unittest.mock import patch
        import openskydive.input_backends as ib

        def fake_run(argv, stdin_text=None, timeout=10):
            raise ib.BackendUnavailable("gtk-launch timed out after 30s")

        with patch.object(ib, "_run", side_effect=fake_run), \
             patch.object(ib.shutil, "which", return_value="/usr/bin/gtk-launch"):
            ib._gtk_launch("LibreOffice Calc")  # must not raise

    def test_press_key_normalizes_key_names(self):
        # Live models emit uppercase keysym names ("TAB", "ENTER")
        # which xdotool silently no-ops — cells never advanced and
        # typed data concatenated into one cell. Normalize to the
        # canonical X11 keysym names.
        import os, shutil
        from unittest.mock import patch
        import openskydive.input_backends as ib
        if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
            self.skipTest("needs DISPLAY + xdotool")
        backend = ib.X11InputBackend()
        sent = []
        with patch.object(ib, "_run", side_effect=lambda argv, **kw: sent.append(argv)):
            backend.press_key(("TAB", "ENTER", "ctrl", "s"))
        self.assertEqual(sent[0][-1], "Tab+Return+ctrl+s")

    def test_ensure_focus_reactivates_expected_window(self):
        # Focus drift (live Calc flow): another window came front
        # between steps; typing must re-activate the expected window
        # first instead of landing in the wrong app.
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        activated = []
        backend._active_window_id = lambda: "222"
        backend._activate_window = lambda wid: activated.append(wid)
        backend._ensure_focus()
        self.assertEqual(activated, ["111"])

    def test_ensure_focus_noop_when_expected_is_active(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        activated = []
        backend._active_window_id = lambda: "111"
        backend._activate_window = lambda wid: activated.append(wid)
        backend._ensure_focus()
        self.assertEqual(activated, [])

    def test_press_key_ensures_focus_before_sending(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        backend._active_window_id = lambda: "999"
        order = []
        backend._activate_window = lambda wid: order.append(("activate", wid))
        with patch.object(ib, "_run",
                          side_effect=lambda argv, **kw: order.append(("run", argv[-1]))):
            backend.press_key(("Tab",))
        self.assertEqual(order[0], ("activate", "111"))
        self.assertEqual(order[-1], ("run", "Tab"))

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


class TestWtypeArgv(unittest.TestCase):
    def test_plain_key_uses_press_release(self):
        self.assertEqual(WaylandInputBackend._wtype_key_argv(("Return",)),
                         ["wtype", "-P", "Return", "-p", "Return"])

    def test_chord_uses_modifier_press_release(self):
        self.assertEqual(WaylandInputBackend._wtype_key_argv(("ctrl", "c")),
                         ["wtype", "-M", "ctrl", "c", "-m", "ctrl"])

    def test_wtype_backend_invocation_via_fake_tool(self):
        # Real subprocess against a fake wtype in PATH: stdin text mode
        # and key argv must match the live-proven atx/wtype interface.
        import json as _json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            bin_dir = os.path.join(d, "bin")
            os.makedirs(bin_dir)
            record = os.path.join(d, "record.json")
            script = os.path.join(bin_dir, "wtype")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n"
                         f"echo \"ARGV:$@\" >> {record}\n"
                         f"cat >> {record}\n")
            os.chmod(script, 0o755)
            saved_env = (os.environ.get("PATH"), os.environ.get("WAYLAND_DISPLAY"))
            os.environ["PATH"] = bin_dir + os.pathsep + (saved_env[0] or "")
            os.environ["WAYLAND_DISPLAY"] = "wayland-test"
            try:
                backend = WaylandInputBackend()
                self.assertEqual(backend.tool, "wtype")
                backend.type_text("hello wayland")
                backend.press_key(("Return",))
            finally:
                if saved_env[0] is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = saved_env[0]
                if saved_env[1] is None:
                    os.environ.pop("WAYLAND_DISPLAY", None)
                else:
                    os.environ["WAYLAND_DISPLAY"] = saved_env[1]
            content = open(record).read()
            self.assertIn("hello wayland", content)          # stdin type mode
            self.assertIn("ARGV:-P Return -p Return", content)  # key press mode


class TestX11DragIncremental(unittest.TestCase):
    def test_drag_streams_incremental_motions(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            record = os.path.join(d, "record.txt")
            bin_dir = os.path.join(d, "bin")
            os.makedirs(bin_dir)
            script = os.path.join(bin_dir, "xdotool")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n"
                         f"printf '%s\n' \"$@\" >> {record}\n")
            os.chmod(script, 0o755)
            saved = (os.environ.get("PATH"), os.environ.get("DISPLAY"))
            os.environ["PATH"] = bin_dir + os.pathsep + (saved[0] or "")
            os.environ["DISPLAY"] = ":99"
            try:
                from openskydive.input_backends import X11InputBackend
                X11InputBackend().drag(100, 100, 220, 180)
            finally:
                for key, val in zip(("PATH", "DISPLAY"), saved):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val
            lines = open(record).read().splitlines()
            self.assertGreaterEqual(lines.count("mousemove"), 7)
            self.assertLess(lines.index("mousedown"), lines.index("mouseup"))

    def test_drag_alt_opt_in_wraps_with_alt_key(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            record = os.path.join(d, "record.txt")
            bin_dir = os.path.join(d, "bin")
            os.makedirs(bin_dir)
            script = os.path.join(bin_dir, "xdotool")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n"
                         f"printf '%s\n' \"$@\" >> {record}\n")
            os.chmod(script, 0o755)
            saved = (os.environ.get("PATH"), os.environ.get("DISPLAY"),
                     os.environ.get("OPENSKYDIVE_X11_DRAG_ALT"))
            os.environ["PATH"] = bin_dir + os.pathsep + (saved[0] or "")
            os.environ["DISPLAY"] = ":99"
            os.environ["OPENSKYDIVE_X11_DRAG_ALT"] = "1"
            try:
                from openskydive.input_backends import X11InputBackend
                X11InputBackend().drag(100, 100, 220, 180)
            finally:
                for key, val in zip(
                        ("PATH", "DISPLAY", "OPENSKYDIVE_X11_DRAG_ALT"),
                        saved):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val
            lines = open(record).read().splitlines()
            self.assertIn("alt", lines)
            self.assertLess(lines.index("keydown"), lines.index("mousedown"))
            self.assertLess(lines.index("mouseup"), lines.index("keyup"))


class TestSwayDragFallback(unittest.TestCase):
    def test_sway_ipc_drag_moves_container_by_delta(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            record = os.path.join(d, "swaymsg-calls.txt")
            bin_dir = os.path.join(d, "bin")
            os.makedirs(bin_dir)
            script = os.path.join(bin_dir, "swaymsg")
            with open(script, "w") as fh:
                fh.write("#!/usr/bin/env python3\n"
                         "import json, sys\n"
                         "if '-t' in sys.argv:\n"
                         "    print(json.dumps({'nodes': [{'id': 5, "
                         "'app_id': 'foot', 'rect': {'x': 100, 'y': 100, "
                         "'width': 700, 'height': 400}, 'nodes': [], "
                         "'floating_nodes': []}], 'floating_nodes': []}))\n"
                         "else:\n"
                         f"    open({record!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
                         "    print(json.dumps([{'success': True}]))\n")
            os.chmod(script, 0o755)
            saved = (os.environ.get("PATH"), os.environ.get("SWAYSOCK"),
                     os.environ.get("WAYLAND_DISPLAY"))
            os.environ["PATH"] = bin_dir + os.pathsep + (saved[0] or "")
            os.environ["SWAYSOCK"] = "/tmp/fake-sway.sock"
            os.environ["WAYLAND_DISPLAY"] = "wayland-test"
            try:
                from openskydive.input_backends import WaylandInputBackend
                backend = WaylandInputBackend()
                self.assertEqual(backend.tool, "wlvirtual")
                backend.drag(300, 200, 420, 280)
            finally:
                for key, val in zip(("PATH", "SWAYSOCK", "WAYLAND_DISPLAY"), saved):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val
            calls = open(record).read()
            self.assertIn("[con_id=5] move right 120 px", calls)
            self.assertIn("[con_id=5] move down 80 px", calls)


if __name__ == "__main__":
    unittest.main()
