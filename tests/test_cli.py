import io
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout

from openskydive.cli import main


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestCli(unittest.TestCase):
    def test_desktop_entry_file_is_launchable(self):
        # Entry-point parity (F7/launch): the repo ships a .desktop
        # launcher so the app can be started from a desktop menu/icon,
        # the Linux analogue of Skydive's sidebar/Dock entry points.
        import pathlib
        path = pathlib.Path(__file__).resolve().parent.parent / "openskydive.desktop"
        text = path.read_text()
        self.assertIn("[Desktop Entry]", text)
        self.assertIn("Name=OpenSkydive", text)
        self.assertIn("Exec=openskydive", text)
        self.assertIn("Terminal=true", text)

    def test_gui_without_tk_or_display_is_clear_error(self):
        import os
        saved = os.environ.pop("DISPLAY", None)
        saved_wl = os.environ.pop("WAYLAND_DISPLAY", None)
        try:
            code, _out, err = run(["--gui", "--display-backend", "synthetic",
                                   "--backend", "mock"])
            self.assertEqual(code, 2)
            self.assertTrue("tkinter" in err or "DISPLAY" in err, err)
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved
            if saved_wl is not None:
                os.environ["WAYLAND_DISPLAY"] = saved_wl

    def test_no_interruptible_plans_flag_runs(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--no-interruptible-plans",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)

    def test_stream_frames_flag_accepted(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--stream-frames", "3",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)

    def test_demo_exit_zero(self):
        code, out, _ = run(["--demo"])
        self.assertEqual(code, 0)
        self.assertIn("DEMO OK", out)

    def test_single_instruction_synthetic_mock(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)

    def test_tier_fastest_notice_and_fps_preset(self):
        from openskydive.cli import TIERS
        self.assertGreater(TIERS["fastest"]["fps"], TIERS["default"]["fps"])
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--tier", "fastest", "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("(tier: fastest", out)
        self.assertIn("executed click", out)

    def test_usage_limit_flag_stops_instruction(self):
        code, out, _ = run(["--display-backend", "synthetic", "--backend", "mock",
                            "--usage-limit-s", "0.001",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("stopped_by=usage-limit", out)

    def test_x11_without_display_is_clear_error(self):
        import os
        saved = os.environ.pop("DISPLAY", None)
        try:
            code, _, err = run(["--display-backend", "x11", "--backend", "mock",
                                "--instruction", "click at 1,1"])
            self.assertEqual(code, 2)
            self.assertIn("DISPLAY", err)
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_voice_flag_uses_real_stt_subprocess(self):
        import os
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "stt.py")
            with open(script, "w") as fh:
                fh.write("print('click at 42,77')\n")
            saved = os.environ.get("OPENSKYDIVE_STT_CMD")
            os.environ["OPENSKYDIVE_STT_CMD"] = f"{sys.executable} {script}"
            try:
                code, out, _ = run(["--voice", "--display-backend", "synthetic",
                                    "--backend", "mock"])
            finally:
                if saved is None:
                    os.environ.pop("OPENSKYDIVE_STT_CMD", None)
                else:
                    os.environ["OPENSKYDIVE_STT_CMD"] = saved
        self.assertEqual(code, 0)
        self.assertIn("[voice] click at 42,77", out)
        self.assertIn("executed click", out)

    def test_events_json_opt_in_writes_text_records_only(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            code, out, _ = run(["--display-backend", "synthetic",
                                "--backend", "mock", "--events-json", path,
                                "--instruction", "click at 42,77"])
            self.assertEqual(code, 0)
            text = open(path).read()
            records = [json.loads(line) for line in text.splitlines() if line]
            self.assertTrue(any(r["kind"] == "executed" for r in records))
            self.assertNotIn("pixels", text)
            self.assertNotIn("/9j/", text)  # no base64 image data

    def test_repl_processes_instruction_and_writes_events(self):
        import json
        import os
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        import openskydive.cli as cli
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            args = SimpleNamespace(
                display_backend="synthetic", backend="mock", overlay="headless",
                model=None, base_url=None, auto_confirm_risky=False,
                fps=50, cursor_speed=4.0, retain_frames=False,
                output_dir="frames", takeover_timeout=0.15, max_seconds=None,
                global_esc=False, events_json=path, provider_timeout_s=None,
                announce=False)
            session, speech_input, _ = cli.build_session(args)
            out = io.StringIO()
            with patch("builtins.input",
                       side_effect=["click at 42,77", "/quit"]), \
                    redirect_stdout(out):
                rc = cli.run_repl(args, session, speech_input)
            self.assertEqual(rc, 0)
            with open(path) as fh:
                text = fh.read()
            records = [json.loads(x) for x in text.splitlines() if x]
            self.assertTrue(any(r["kind"] == "executed" for r in records))
            self.assertNotIn("pixels", text)

    def test_provider_timeout_flag_smoke(self):
        code, out, _ = run(["--display-backend", "synthetic",
                            "--backend", "mock", "--provider-timeout-s", "5",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)

    def test_announce_flag_smoke(self):
        code, out, _ = run(["--display-backend", "synthetic",
                            "--backend", "mock", "--announce",
                            "--instruction", "click at 42,77"])
        self.assertEqual(code, 0)
        self.assertIn("executed click", out)
        self.assertIn("speak", out)

    def test_voice_audio_stream_requires_source(self):
        import os
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENSKYDIVE_RECORD_STREAM_CMD", None)
            code, out, _err = run(["--voice-audio-stream",
                                   "--backend", "realtime-audio",
                                   "--display-backend", "synthetic"])
        self.assertEqual(code, 2)
        self.assertIn("audio stream:", out)
        self.assertIn("unavailable", out)

    def test_voice_audio_stream_segments_realtime_audio(self):
        # Realtime loop: a finite recorder emitting 3 s of PCM with a
        # 1 s segment size must drive THREE per-segment session steps
        # (fresh frame + segment each), not one whole-recording step.
        # D1 endpoint is unreachable here, so segments run but nothing
        # executes (exit 1) — what is asserted is segment consumption.
        import os
        emit = ("python3 -c 'import sys;"
                "sys.stdout.buffer.write(b\"\\x01\\x00\"*48000)'")
        with patch.dict(os.environ,
                        {"OPENSKYDIVE_RECORD_STREAM_CMD": emit,
                         "OPENSKYDIVE_D1_URL": "http://127.0.0.1:9/v1/systemone",
                         "OPENSKYDIVE_PROVIDER_TIMEOUT": "3"}):
            code, out, err = run(["--voice-audio-stream",
                                  "--backend", "d1-omni",
                                  "--display-backend", "synthetic",
                                  "--voice-audio-segment-s", "1"])
        self.assertEqual(code, 1, err)
        self.assertEqual(out.count("audio segment"), 3, out)

    def test_voice_audio_stream_bad_recorder_is_clear_error(self):
        import os
        with patch.dict(os.environ,
                        {"OPENSKYDIVE_RECORD_STREAM_CMD": "/nonexistent/recorder-xyz"}):
            code, _out, err = run(["--voice-audio-stream",
                                   "--backend", "realtime-audio",
                                   "--display-backend", "synthetic"])
        self.assertEqual(code, 2)
        self.assertIn("failed to start", err)

    def test_openai_backend_without_key_is_clear_error(self):
        import os
        saved = os.environ.pop("OPENAI_API_KEY", None)
        try:
            code, _, err = run(["--backend", "openai-compatible",
                                "--instruction", "click"])
            self.assertEqual(code, 2)
            self.assertIn("OPENAI_API_KEY", err)
        finally:
            if saved is not None:
                os.environ["OPENAI_API_KEY"] = saved


if __name__ == "__main__":
    unittest.main()
