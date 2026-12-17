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

    def test_wait_action_sleeps_requested_seconds(self):
        sleeps = []
        ex = ActionExecutor(SyntheticInputBackend(), sleep=sleeps.append)
        delay = ex.execute(Action("wait", {"seconds": 2}))
        self.assertEqual(delay, 0.0)
        self.assertEqual(sleeps, [2.0])

    def test_wait_condition_early_exits_when_window_title_appears(self):
        backend = SyntheticInputBackend(
            windows=[{"id": "1", "title": "LibreOffice Writer"}])
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            backend.windows.append({"id": "2", "title": "Save As - Writer"})

        ex = ActionExecutor(backend, sleep=fake_sleep)
        delay = ex.execute(Action("wait", {
            "seconds": 2.0, "until_window_title": "save as"}))
        self.assertEqual(delay, 0.0)
        self.assertEqual(sleeps, [0.05])

    def test_wait_condition_timeout_falls_back_to_seconds_cap(self):
        backend = SyntheticInputBackend(windows=[])
        sleeps = []
        ex = ActionExecutor(backend, sleep=sleeps.append)
        delay = ex.execute(Action("wait", {
            "seconds": 0.3, "until_window_title": "Never Appears"}))
        self.assertEqual(delay, 0.0)
        self.assertAlmostEqual(sum(sleeps), 0.3, places=6)
        self.assertTrue(all(0 < s <= 0.0500001 for s in sleeps))

    def test_wait_condition_window_gone_early_exits(self):
        backend = SyntheticInputBackend(windows=["Save As"])
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            backend.windows.clear()

        ex = ActionExecutor(backend, sleep=fake_sleep)
        ex.execute(Action("wait", {
            "seconds": 1.5, "until_window_gone": "save as"}))
        self.assertEqual(sleeps, [0.05])

    def test_wait_condition_file_exists_and_min_bytes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out.odp")
            with open(path, "wb"):
                pass
            sleeps = []

            def fake_sleep(sec):
                sleeps.append(sec)
                with open(path, "wb") as fh:
                    fh.write(b"data")

            ex = ActionExecutor(SyntheticInputBackend(), sleep=fake_sleep)
            ex.execute(Action("wait", {
                "seconds": 2.0,
                "until_file_exists": path,
                "until_file_min_bytes": 3,
            }))
            self.assertEqual(sleeps, [0.05])

    def test_wait_condition_file_gone_early_exits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.txt")
            with open(path, "w") as fh:
                fh.write("x")
            sleeps = []

            def fake_sleep(sec):
                sleeps.append(sec)
                os.unlink(path)

            ex = ActionExecutor(SyntheticInputBackend(), sleep=fake_sleep)
            ex.execute(Action("wait", {
                "seconds": 1.0, "until_file_gone": path}))
            self.assertEqual(sleeps, [0.05])

    def test_wait_condition_already_met_does_not_consult_poll(self):
        backend = SyntheticInputBackend(windows=["Save As"])

        def poll():
            raise AssertionError("poll must not run when no sleep is needed")

        sleeps = []
        ex = ActionExecutor(backend, sleep=sleeps.append, poll=poll)
        ex.execute(Action("wait", {
            "seconds": 2.0, "until_window_title": "Save As"}))
        self.assertEqual(sleeps, [])

    def test_wait_condition_is_steer_preemptible(self):
        from openskydive.input_backends import ActionPreempted
        sleeps = []
        polls = {"n": 0}

        def poll():
            polls["n"] += 1
            return polls["n"] >= 1

        ex = ActionExecutor(SyntheticInputBackend(), sleep=sleeps.append,
                            poll=poll)
        with self.assertRaises(ActionPreempted):
            ex.execute(Action("wait", {
                "seconds": 2.0, "until_window_title": "Never"}))
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.01)

    def test_wait_condition_false_poll_does_not_preempt(self):
        backend = SyntheticInputBackend(windows=[])
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            if sum(sleeps) >= 0.02:
                backend.windows.append("Save As")

        ex = ActionExecutor(backend, sleep=fake_sleep, poll=lambda: False)
        ex.execute(Action("wait", {
            "seconds": 1.0, "until_window_title": "Save As"}))
        self.assertLess(sum(sleeps), 0.1)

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
        self.assertEqual(_app_candidates("Files (Nemo)")[0], "nemo")
        self.assertEqual(_app_candidates("Files app (Nemo)")[0], "nemo")
        self.assertEqual(_app_candidates("Text Editor (xed)")[0], "org.x.editor")
        self.assertEqual(_app_candidates("Calculator app")[0],
                         "org.gnome.Calculator")

    def test_x11_open_app_tries_candidates_until_success(self):
        import os, shutil
        from unittest.mock import patch
        import openskydive.input_backends as ib
        if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
            self.skipTest("needs DISPLAY + xdotool")
        backend = ib.X11InputBackend()
        tried = []

        def _gtk_launch_fake(app):
            cands = ib._app_candidates(app)
            tried.append(cands[0])
            if len(tried) == 1:
                # first candidate failed; next candidate is still tried
                raise ib.BackendUnavailable("gtk-launch failed (2): no such app")

        with patch.object(ib, "_gtk_launch", side_effect=_gtk_launch_fake):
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

    def test_impress_launch_dismisses_template_dialog_window(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        seq = [
            [{"id": "main", "title": "Untitled 1 \u2014 LibreOffice Impress"}],
            [{"id": "dlg", "title": "Select a Template"}],
            [{"id": "dlg", "title": "Select a Template"}],
            [],
        ]
        b.list_windows = lambda: seq.pop(0) if seq else []
        runs = []
        with patch.object(
                ib, "_run",
                side_effect=lambda argv, **kw: runs.append(list(argv))), \
                patch.object(ib.time, "sleep", lambda s: None):
            self.assertTrue(b._dismiss_impress_template_dialog(timeout=1))
        self.assertIn(["xdotool", "windowclose", "dlg"], runs)
        self.assertFalse(any("key" in r for r in runs))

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

    def test_gtk_launch_slow_process_detaches_without_blocking(self):
        # gtk-launch stayed alive ~30s on this desktop while apps
        # started; after a short wait, detach and let focus polling
        # find the window instead of stalling the action loop.
        import time as _time
        from unittest.mock import patch
        import openskydive.input_backends as ib

        class FakeProc:
            def wait(self, timeout=None):
                if timeout is not None:
                    raise ib.subprocess.TimeoutExpired(["gtk-launch"], timeout)
                _time.sleep(0.01)
                return 0

        t0 = _time.monotonic()
        with patch.object(ib.subprocess, "Popen", return_value=FakeProc()), \
             patch.object(ib.shutil, "which", return_value="/usr/bin/gtk-launch"):
            ib._gtk_launch("LibreOffice Calc")  # must not raise or block
        self.assertLess(_time.monotonic() - t0, 1.0)

    def test_app_match_tokens_cover_display_names(self):
        from openskydive.input_backends import _app_match_tokens
        self.assertIn("nemo", _app_match_tokens("Files"))
        self.assertIn("xed", _app_match_tokens("Text Editor"))
        self.assertIn("calculator", _app_match_tokens("Calculator"))
        self.assertIn("calendar", _app_match_tokens("Calendar"))

    def test_find_app_window_skips_desktop_and_prefers_active(self):
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        b._search_class_windows = lambda tok: ["10", "20", "30"] if tok == "nemo" else []
        titles = {"10": "Desktop", "20": "Documents", "30": "Music"}
        b._window_title = lambda wid: titles.get(str(wid), "")
        b._xprop_window = lambda wid, prop: (
            '"nemo", "Nemo"' if prop == "WM_CLASS" else "")
        b._active_window_id = lambda: "30"
        self.assertEqual(b._find_app_window("Files"), "30")
        b._active_window_id = lambda: "999"
        self.assertEqual(b._find_app_window("Files"), "20")

    def test_find_app_window_rejects_calc_substring_collision(self):
        # xdotool --class calc matches gnome-calculator by substring;
        # LibreOffice Calc must not focus GNOME Calculator instead of
        # launching its own window.
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        classes = {
            "calcwin": '"gnome-calculator", "Gnome-calculator"',
            "lowin": '"libreoffice", "libreoffice-calc"',
        }
        titles = {
            "calcwin": "Calculator",
            "lowin": "Untitled 1 \u2014 LibreOffice Calc",
        }
        b._search_class_windows = lambda tok: list(classes)
        b._window_title = lambda wid: titles.get(str(wid), "")
        b._xprop_window = lambda wid, prop: (
            classes.get(str(wid), "") if prop == "WM_CLASS" else "")
        b.list_windows = lambda: [
            {"id": k, "title": v} for k, v in titles.items()]
        b._active_window_id = lambda: "calcwin"
        self.assertEqual(b._find_app_window("LibreOffice Calc"), "lowin")
        # Fallback title matching also must not use raw substring "calc".
        b._search_class_windows = lambda tok: []
        b.list_windows = lambda: [{"id": "calcwin", "title": "Calculator"}]
        self.assertIsNone(b._find_app_window("LibreOffice Calc"))

    def test_class_matches_token_requires_whole_component(self):
        from openskydive.input_backends import _class_matches_token
        prop = '"gnome-calculator", "Gnome-calculator"'
        self.assertTrue(_class_matches_token(prop, "gnome-calculator"))
        self.assertFalse(_class_matches_token(prop, "calc"))
        self.assertFalse(_class_matches_token(prop, "calculator"))
        self.assertTrue(_class_matches_token(
            '"org.gnome.Calculator", "org.gnome.Calculator"', "calculator"))

    def test_x11_list_windows_uses_wmctrl_fast_path(self):
        import types
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            self.assertEqual(argv[:2], ["wmctrl", "-l"])
            return types.SimpleNamespace(
                returncode=0,
                stdout=("0x064000e4  0 host Editor \u2014 notes.txt\n"
                        "0x0a000325  0 host Untitled \u2014 LibreOffice Writer\n"
                        "malformed line\n"))
        with patch.object(ib.subprocess, "run", side_effect=fake_run):
            wins = b.list_windows()
        self.assertEqual(len(calls), 1)
        self.assertEqual(wins, [
            {"id": str(0x064000e4), "title": "Editor \u2014 notes.txt"},
            {"id": str(0x0a000325),
             "title": "Untitled \u2014 LibreOffice Writer"},
        ])

    def test_x11_list_windows_falls_back_to_xdotool(self):
        import types
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            if argv[0] == "wmctrl":
                raise FileNotFoundError("wmctrl")
            if argv[:3] == ["xdotool", "search", "--onlyvisible"]:
                return types.SimpleNamespace(returncode=0, stdout="111\n222\n")
            if argv[:2] == ["xdotool", "getwindowname"]:
                return types.SimpleNamespace(
                    returncode=0, stdout="App " + argv[2] + "\n")
            raise AssertionError(argv)
        with patch.object(ib.subprocess, "run", side_effect=fake_run):
            wins = b.list_windows()
        self.assertEqual(wins, [{"id": "111", "title": "App 111"},
                                {"id": "222", "title": "App 222"}])
        self.assertEqual(calls[0], ["wmctrl", "-l"])

    def test_open_app_polls_new_window_at_short_interval(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        seqs = [["1"], ["1"], ["1", "2"]]
        b._visible_window_ids = lambda: seqs.pop(0) if seqs else ["1", "2"]
        b._find_app_window = lambda app: None
        b._activate_window = lambda wid: True
        b._track_focus = lambda: None
        b._expected_window = None
        sleeps = []

        def fake_launch(app, on_phase):
            on_phase("before")
            on_phase("after")

        with patch.object(ib, "_launch_app", side_effect=fake_launch), \
             patch.object(ib.time, "sleep", sleeps.append):
            b.open_app("Calculator")
        self.assertEqual(b._expected_window, "2")
        self.assertTrue(sleeps)
        self.assertTrue(all(0 < s <= 0.1 for s in sleeps))

    def test_evince_document_viewer_launches_binary_directly(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        calls = []
        with patch.object(
                ib.shutil, "which",
                side_effect=lambda name: "/usr/bin/evince"
                if name == "evince" else None), \
                patch.object(ib, "_spawn_detached",
                             side_effect=lambda argv: calls.append(argv)), \
                patch.object(ib, "_gtk_launch",
                             side_effect=AssertionError("must not gtk-launch")):
            self.assertEqual(ib._launch_app("Document Viewer (Evince)"), "app")
        self.assertEqual(calls, [["/usr/bin/evince"]])

    def test_libreoffice_writer_launches_with_norestore_argv(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        calls = []
        with patch.object(
                ib.shutil, "which",
                side_effect=lambda name: "/usr/bin/soffice"
                if name in ("soffice", "libreoffice") else None), \
                patch.object(ib, "_spawn_detached",
                             side_effect=lambda argv: calls.append(argv)), \
                patch.object(ib, "_gtk_launch",
                             side_effect=AssertionError("must not gtk-launch")):
            self.assertEqual(ib._launch_app("LibreOffice Writer"), "app")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/usr/bin/soffice")
        self.assertIn("--norestore", calls[0])
        self.assertIn("--writer", calls[0])
        self.assertNotIn("gtk-launch", calls[0])

    def test_libreoffice_calc_launches_with_norestore_argv(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        calls = []
        with patch.object(
                ib.shutil, "which",
                side_effect=lambda name: "/usr/bin/soffice"
                if name == "soffice" else None), \
                patch.object(ib, "_spawn_detached",
                             side_effect=lambda argv: calls.append(argv)):
            self.assertEqual(ib._launch_app("LibreOffice Calc"), "app")
        self.assertIn("--norestore", calls[0])
        self.assertIn("--calc", calls[0])

    def test_open_app_reactivates_existing_window_when_no_new_window(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        b._visible_window_ids = lambda: ["55", "77"]
        b._find_app_window = lambda app: "77"
        b._activate_window = lambda wid: activated.append(wid)
        b._track_focus = lambda: None
        b._expected_window = None
        activated = []

        def fake_launch(app, on_phase):
            on_phase("before")
            on_phase("after")

        with patch.object(ib, "_launch_app", side_effect=fake_launch), \
             patch.object(ib.time, "sleep", lambda s: None):
            b.open_app("Files")
        self.assertEqual(activated, ["77"])
        self.assertEqual(b._expected_window, "77")

    def test_open_app_focuses_existing_before_launching(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        b._find_app_window = lambda app: "77"
        b._activate_window = lambda wid: activated.append(wid)
        b._track_focus = lambda: None
        b._expected_window = None
        activated = []
        with patch.object(ib, "_launch_app",
                          side_effect=AssertionError("must not launch duplicate")):
            b.open_app("Calculator")
        self.assertEqual(activated, ["77"])
        self.assertEqual(b._expected_window, "77")

    def test_open_app_prefers_new_window_when_one_appears(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        seqs = [["1"], ["1", "2"], ["1", "2"]]
        b._visible_window_ids = lambda: seqs.pop(0) if seqs else ["1", "2"]
        b._find_app_window = lambda app: None
        b._activate_window = lambda wid: activated.append(wid)
        b._track_focus = lambda: None
        b._expected_window = None
        activated = []

        def fake_launch(app, on_phase):
            on_phase("before")
            on_phase("after")

        with patch.object(ib, "_launch_app", side_effect=fake_launch), \
             patch.object(ib.time, "sleep", lambda s: None):
            b.open_app("Calculator")
        self.assertEqual(activated, ["2"])
        self.assertEqual(b._expected_window, "2")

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

    def test_ensure_focus_follows_transient_dialog(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        backend._active_window_id = lambda: "222"
        backend._window_pid = lambda wid: ""
        backend._xprop_window = lambda wid, prop: (
            "WM_TRANSIENT_FOR(WINDOW): window id # 0x6f"
            if wid == "222" and prop == "WM_TRANSIENT_FOR" else "")
        activated = []
        backend._activate_window = lambda wid: activated.append(wid)
        backend._ensure_focus()
        self.assertEqual(activated, [])
        self.assertEqual(backend._expected_window, "222")

    def test_ensure_focus_follows_same_pid_window(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        backend._active_window_id = lambda: "333"
        backend._xprop_window = lambda wid, prop: ""
        backend._window_pid = lambda wid: "77" if wid in ("111", "333") else ""
        activated = []
        backend._activate_window = lambda wid: activated.append(wid)
        backend._ensure_focus()
        self.assertEqual(activated, [])
        self.assertEqual(backend._expected_window, "333")

    def test_ensure_focus_fails_closed_when_activation_does_not_take(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = "111"
        backend._active_window_id = lambda: "999"
        backend._same_app_or_dialog = lambda active, expected: False
        backend._visible_window_ids = lambda: ["111"]
        backend._activate_window = lambda wid: False
        with self.assertRaises(ib.BackendUnavailable):
            backend._ensure_focus()

    def test_activate_window_polls_until_active_matches(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        seq = ["999", "999", "111"]
        backend._active_window_id = lambda: seq.pop(0) if seq else "111"
        calls = []

        class Result:
            returncode = 0

        with patch.object(ib.subprocess, "run",
                          side_effect=lambda argv, **kw: calls.append(list(argv)) or Result()), \
             patch.object(ib.time, "sleep", lambda s: None):
            self.assertTrue(backend._activate_window("111"))
        self.assertIn(["xdotool", "windowactivate", "111"], calls)
        self.assertIn(["xdotool", "windowraise", "111"], calls)

    def test_open_app_does_not_clobber_target_during_async_focus(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        b = object.__new__(ib.X11InputBackend)
        seqs = [["1"], ["1", "2"], ["1", "2"]]
        b._visible_window_ids = lambda: seqs.pop(0) if seqs else ["1", "2"]
        b._find_app_window = lambda app: None
        activated = []
        b._activate_window = lambda wid: activated.append(wid)
        b._expected_window = None
        b._track_focus = lambda: (_ for _ in ()).throw(
            AssertionError("must not overwrite launched target"))

        def fake_launch(app, on_phase):
            on_phase("before")
            on_phase("after")

        with patch.object(ib, "_launch_app", side_effect=fake_launch), \
             patch.object(ib.time, "sleep", lambda s: None):
            b.open_app("Calculator")
        self.assertEqual(activated, ["2"])
        self.assertEqual(b._expected_window, "2")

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

    def test_drag_sleeps_are_bounded(self):
        import openskydive.input_backends as ib
        from unittest.mock import patch
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = None
        sleeps = []
        with patch.object(ib, "_run", side_effect=lambda *a, **k: None), \
             patch.object(ib.time, "sleep", sleeps.append):
            backend.drag(0, 0, 100, 100)
        self.assertGreaterEqual(len(sleeps), 5)
        self.assertLess(sum(sleeps), 0.8)
        self.assertGreaterEqual(sleeps[0], 0.1)
        self.assertLessEqual(sleeps[0], 0.2)
        self.assertEqual(backend.held_buttons, [])
        self.assertEqual(backend.held_keys, [])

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


class TestHeldInputCleanup(unittest.TestCase):
    def test_synthetic_drag_and_press_release_on_failure_and_idempotent(self):
        b = SyntheticInputBackend()
        orig = b._record
        def boom(action):
            raise OSError("simulated input failure")
        b._record = boom
        with self.assertRaises(OSError):
            b.drag(1, 2, 3, 4)
        self.assertEqual(b.held_buttons, [])
        with self.assertRaises(OSError):
            b.press_key(("ctrl", "c"))
        self.assertEqual(b.held_keys, [])
        b.mouse_down(1)
        b.key_down("shift")
        self.assertTrue(b.user_active() is False)
        b.simulate_user_move(5, 6)
        self.assertTrue(b.user_active())
        self.assertEqual(b.release_all(), [("button", 1), ("key", "shift")])
        self.assertEqual(b.release_all(), [])
        self.assertEqual(b.let_go(), [])
        self.assertEqual(b.held_buttons, [])
        self.assertEqual(b.held_keys, [])
        self.assertFalse(b.user_modifier_pressed())
        b._record = orig

    def test_x11_drag_releases_mouse_and_alt_on_exception(self):
        import openskydive.input_backends as ib
        from unittest.mock import patch
        backend = object.__new__(ib.X11InputBackend)
        backend._expected_window = None
        calls = []
        move_count = {"n": 0}
        def fake_run(argv, **kw):
            calls.append(list(argv))
            if argv[1] == "mousemove":
                move_count["n"] += 1
                if move_count["n"] >= 2:
                    raise OSError("motion failed")
        saved = os.environ.get("OPENSKYDIVE_X11_DRAG_ALT")
        os.environ["OPENSKYDIVE_X11_DRAG_ALT"] = "1"
        try:
            with patch.object(ib, "_run", side_effect=fake_run), \
                 patch.object(ib.time, "sleep", lambda s: None):
                with self.assertRaises(OSError):
                    backend.drag(0, 0, 100, 100)
        finally:
            if saved is None:
                os.environ.pop("OPENSKYDIVE_X11_DRAG_ALT", None)
            else:
                os.environ["OPENSKYDIVE_X11_DRAG_ALT"] = saved
        self.assertIn(["xdotool", "mouseup", "1"], calls)
        self.assertIn(["xdotool", "keyup", "alt"], calls)
        self.assertLess(calls.index(["xdotool", "mouseup", "1"]),
                        calls.index(["xdotool", "keyup", "alt"]))
        self.assertEqual(backend.held_buttons, [])
        self.assertEqual(backend.held_keys, [])

    def test_x11_release_all_idempotent_and_safe_on_error(self):
        import openskydive.input_backends as ib
        from unittest.mock import patch
        backend = object.__new__(ib.X11InputBackend)
        backend.held_buttons = [1, 3]
        backend.held_keys = ["alt"]
        calls = []
        def fake_run(argv, **kw):
            calls.append(list(argv))
            raise OSError("display gone")
        with patch.object(ib, "_run", side_effect=fake_run):
            released = backend.release_all()
        self.assertEqual(released,
                         [("button", 3), ("button", 1), ("key", "alt")])
        self.assertEqual(len(backend.last_cleanup_errors), 3)
        self.assertEqual(backend.held_buttons, [])
        self.assertEqual(backend.held_keys, [])
        n = len(calls)
        self.assertEqual(backend.release_all(), [])
        self.assertEqual(backend.let_go(), [])
        self.assertEqual(len(calls), n)

    def test_x11_user_modifier_guard_returns_false_without_display(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.X11InputBackend)
        saved = os.environ.pop("DISPLAY", None)
        try:
            self.assertFalse(backend.user_modifier_pressed())
            backend.user_moved = True
            self.assertTrue(backend.user_active())
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_executor_calls_release_on_exception_and_preemption(self):
        from openskydive.input_backends import ActionExecutor, ActionPreempted
        from unittest.mock import patch
        import openskydive.input_backends as ib
        class FakeBackend:
            def __init__(self, fail=False):
                self.releases = 0
                self.fail = fail
            def drag(self, *a):
                if self.fail:
                    raise OSError("drag broke")
            def click(self, *a):
                return None
            def release_all(self):
                self.releases += 1
                return []
        b = FakeBackend(fail=True)
        ex = ActionExecutor(b, sleep=lambda s: None)
        with self.assertRaises(OSError):
            ex.execute(Action("drag", {"x1": 1, "y1": 2, "x": 3, "y": 4}))
        self.assertEqual(b.releases, 1)
        b2 = FakeBackend()
        ex2 = ActionExecutor(b2, sleep=lambda s: None,
                             poll=lambda: True)
        with self.assertRaises(ActionPreempted):
            ex2.execute(Action("click", {"x": 1, "y": 2}))
        self.assertEqual(b2.releases, 1)

    def test_wayland_ydotool_drag_releases_button_on_exception(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        backend.tool = "ydotool"
        backend._vk = None
        backend._ptr = None
        backend.held_buttons = []
        backend.held_keys = []
        calls = []
        def fake_ydotool(*args, stdin_text=None):
            calls.append(args)
            if args == ("mousemove", "-x", "20", "-y", "30"):
                raise OSError("move failed")
        backend._ydotool = fake_ydotool
        with self.assertRaises(OSError):
            backend.drag(10, 10, 20, 30)
        self.assertIn(("mousedown", "0xC0"), calls)
        self.assertEqual(calls[-1], ("mouseup", "0xC0"))
        self.assertEqual(backend.held_buttons, [])
        self.assertEqual(backend.release_all(), [])
        self.assertEqual(backend.let_go(), [])
        self.assertFalse(backend.user_modifier_pressed())
        self.assertFalse(backend.user_active())
        backend.user_moved = True
        self.assertTrue(backend.user_active())

    def test_wayland_release_all_idempotent(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        backend.tool = "ydotool"
        backend._vk = None
        backend._ptr = None
        backend.held_buttons = ["0xC0"]
        backend.held_keys = ["ctrl"]
        calls = []
        backend._ydotool = lambda *a, stdin_text=None: calls.append(a)
        released = backend.release_all()
        self.assertEqual(released, [("button", "0xC0"), ("key", "ctrl")])
        self.assertEqual(calls, [("mouseup", "0xC0"), ("keyup", "ctrl")])
        n = len(calls)
        self.assertEqual(backend.release_all(), [])
        self.assertEqual(backend.let_go(), [])
        self.assertEqual(len(calls), n)

    def test_wayland_ydotool_drag_mock_subprocess_releases_button(self):
        import subprocess
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        backend.tool = "ydotool"
        backend._vk = None
        backend._ptr = None
        backend.held_buttons = []
        backend.held_keys = []
        backend.last_cleanup_errors = []
        calls = []
        def fake_run(argv, **kw):
            calls.append(list(argv))
            # args: ydotool mousemove -x 20 -y 30 fails; everything else ok
            if argv[:5] == ["ydotool", "mousemove", "-x", "20", "-y"]:
                raise subprocess.CalledProcessError(1, argv, stderr="no")
            return None
        with patch.object(ib.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(ib.BackendUnavailable):
                backend.drag(10, 10, 20, 30)
        self.assertIn(["ydotool", "mousedown", "0xC0"], calls)
        self.assertEqual(calls[-1], ["ydotool", "mouseup", "0xC0"])
        self.assertEqual(backend.held_buttons, [])

    def test_wayland_ydotool_press_key_attempts_keyup_on_error(self):
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        backend.tool = "ydotool"
        backend._vk = None
        backend._ptr = None
        calls = []
        def fake(*args, stdin_text=None):
            calls.append(args)
            if args[0] == "key":
                raise OSError("key failed")
        backend._ydotool = fake
        with self.assertRaises(OSError):
            backend.press_key(("ctrl", "c"))
        self.assertIn(("keyup", "c"), calls)
        self.assertIn(("keyup", "ctrl"), calls)


if __name__ == "__main__":
    unittest.main()


class TestOpenUrlAndAppFallback(unittest.TestCase):
    def test_executor_dispatches_open_url_with_delay(self):
        from openskydive.input_backends import _BASE_DELAY
        backend = SyntheticInputBackend()
        sleeps = []
        ex = ActionExecutor(backend, sleep=sleeps.append)
        action = Action("open_url", {"url": "https://www.youtube.com"}, "p")
        delay = ex.execute(action)
        self.assertEqual([a.kind for a in backend.executed], ["open_url"])
        self.assertEqual(backend.executed[0].args,
                         {"url": "https://www.youtube.com"})
        self.assertAlmostEqual(delay, _BASE_DELAY["open_url"])
        self.assertEqual(sleeps, [_BASE_DELAY["open_url"]])

    def test_open_url_prefers_chrome_argv_no_shell(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        calls = []
        which = {
            "google-chrome": "/usr/bin/google-chrome",
            "chromium": "/usr/bin/chromium",
        }
        with patch.object(ib.shutil, "which",
                          side_effect=lambda name: which.get(name)), \
             patch.object(ib.subprocess, "Popen",
                          side_effect=lambda *a, **kw: calls.append((a, kw))):
            ib._open_url("https://www.youtube.com/watch?v=abc&t=1")
        self.assertEqual(len(calls), 1)
        args, kw = calls[0]
        self.assertEqual(args[0],
                         ["/usr/bin/google-chrome", "--new-window",
                          "https://www.youtube.com/watch?v=abc&t=1"])
        self.assertNotIn("shell", kw)
        self.assertTrue(kw.get("start_new_session"))
        self.assertIs(kw.get("stdout"), ib.subprocess.DEVNULL)
        self.assertIs(kw.get("stderr"), ib.subprocess.DEVNULL)

    def test_open_url_browser_fallbacks(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        url = "https://example.com/a?b=1"
        cases = [
            ({"chromium": "/usr/bin/chromium"},
             ["/usr/bin/chromium", "--new-window", url]),
            ({"xdg-open": "/usr/bin/xdg-open"},
             ["/usr/bin/xdg-open", url]),
            ({"gio": "/usr/bin/gio"},
             ["/usr/bin/gio", "open", url]),
        ]
        for which, expected in cases:
            with self.subTest(expected=expected[0]):
                calls = []
                with patch.object(ib.shutil, "which",
                                  side_effect=lambda name, w=which: w.get(name)), \
                     patch.object(ib.subprocess, "Popen",
                                  side_effect=lambda *a, **kw: calls.append((a, kw))):
                    ib._open_url(url)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0][0], expected)
                self.assertNotIn("shell", calls[0][1])

    def test_open_url_webbrowser_last_resort_and_total_failure(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        url = "https://example.com"
        with patch.object(ib.shutil, "which", return_value=None), \
             patch.object(ib.webbrowser, "open", return_value=True) as wb, \
             patch.object(ib.subprocess, "Popen") as popen:
            ib._open_url(url)
        wb.assert_called_once_with(url, new=2)
        popen.assert_not_called()
        with patch.object(ib.shutil, "which", return_value=None), \
             patch.object(ib.webbrowser, "open", return_value=False):
            with self.assertRaises(ib.BackendUnavailable) as cm:
                ib._open_url(url)
        self.assertIn("no browser", str(cm.exception))
        self.assertIn("xdg-open", str(cm.exception))

    def test_open_url_popen_error_becomes_backend_unavailable(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        with patch.object(ib.shutil, "which",
                          side_effect=lambda n: "/usr/bin/google-chrome"
                          if n == "google-chrome" else None), \
             patch.object(ib.subprocess, "Popen",
                          side_effect=OSError("spawn failed")):
            with self.assertRaises(ib.BackendUnavailable) as cm:
                ib._open_url("https://example.com")
        self.assertIn("could not launch", str(cm.exception))

    def test_open_app_url_or_domain_routes_to_open_url(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        opened = []
        with patch.object(ib, "_open_url", side_effect=opened.append), \
             patch.object(ib, "_gtk_launch",
                          side_effect=AssertionError("must not gtk-launch URL")), \
             patch.object(ib.subprocess, "Popen",
                          side_effect=AssertionError("must not spawn directly")):
            backend.open_app("https://example.com/path?q=1")
            backend.open_app("youtube.com/watch?v=123")
        self.assertEqual(opened, [
            "https://example.com/path?q=1",
            "https://youtube.com/watch?v=123",
        ])

    def test_open_app_known_web_service_falls_back_to_browser_url(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        expected = {
            "youtube": "https://www.youtube.com",
            "google": "https://www.google.com",
            "gmail": "https://mail.google.com",
            "maps": "https://maps.google.com",
            "github": "https://github.com",
            "twitter": "https://x.com",
            "x": "https://x.com",
            "netflix": "https://www.netflix.com",
        }
        for app, url in expected.items():
            with self.subTest(app=app):
                opened = []
                with patch.object(ib.shutil, "which",
                                  side_effect=lambda n: "/usr/bin/gtk-launch"
                                  if n == "gtk-launch" else None), \
                     patch.object(ib, "_gtk_launch",
                                  side_effect=ib.BackendUnavailable(
                                      "gtk-launch: no such application")), \
                     patch.object(ib, "_open_url", side_effect=opened.append):
                    backend.open_app(app)
                self.assertEqual(opened, [url])

    def test_open_app_browser_alias_launches_browser_binary_detached(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        calls = []
        def which(name):
            if name == "gtk-launch":
                return "/usr/bin/gtk-launch"
            if name == "google-chrome":
                return "/usr/bin/google-chrome"
            return None
        with patch.object(ib.shutil, "which", side_effect=which), \
             patch.object(ib, "_gtk_launch",
                          side_effect=ib.BackendUnavailable("no such app")), \
             patch.object(ib.subprocess, "Popen",
                          side_effect=lambda *a, **kw: calls.append((a, kw))):
            backend.open_app("Chrome")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0],
                         ["/usr/bin/google-chrome", "--new-window"])
        self.assertTrue(calls[0][1].get("start_new_session"))
        self.assertNotIn("shell", calls[0][1])

    def test_open_app_unknown_failure_is_clear_and_suggests_open_url(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        with patch.object(ib.shutil, "which",
                          side_effect=lambda n: "/usr/bin/gtk-launch"
                          if n == "gtk-launch" else None), \
             patch.object(ib, "_gtk_launch",
                          side_effect=ib.BackendUnavailable(
                              "gtk-launch: no such application")):
            with self.assertRaises(ib.BackendUnavailable) as cm:
                backend.open_app("nope")
        msg = str(cm.exception)
        self.assertIn("nope", msg)
        self.assertIn("open_url", msg)
        self.assertIn("tried", msg)
        self.assertLess(len(msg), 300)

    def test_open_app_rejects_sentence_and_long_names_before_gtk_launch(self):
        from unittest.mock import patch
        import openskydive.input_backends as ib
        backend = object.__new__(ib.WaylandInputBackend)
        sentence = "Chrome navigate to YouTube and play video"
        with patch.object(ib, "_gtk_launch",
                          side_effect=AssertionError("must not launch sentence")), \
             patch.object(ib.subprocess, "Popen",
                          side_effect=AssertionError("must not spawn sentence")):
            for bad in (sentence, "a" * 81):
                with self.subTest(bad=bad[:20]):
                    with self.assertRaises(ib.BackendUnavailable) as cm:
                        backend.open_app(bad)
                    self.assertIn("open_url", str(cm.exception))
            # Spaces in legitimate app names are still accepted and reach
            # the normal gtk-launch path.
            with patch.object(ib.shutil, "which",
                              side_effect=lambda n: "/usr/bin/gtk-launch"
                              if n == "gtk-launch" else None), \
                 patch.object(ib, "_gtk_launch") as gtk:
                backend.open_app("Visual Studio Code")
            gtk.assert_called_once_with("Visual Studio Code")

    def test_synthetic_open_app_url_records_open_url(self):
        b = SyntheticInputBackend()
        b.open_app("youtube.com/watch?v=1")
        self.assertEqual([a.kind for a in b.executed], ["open_url"])
        self.assertEqual(b.executed[0].args["url"],
                         "https://youtube.com/watch?v=1")
