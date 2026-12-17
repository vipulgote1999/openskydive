import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "hex_stt.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def write_shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@contextlib.contextmanager
def patched_env(updates: dict, remove: tuple = ()):
    saved = {k: os.environ.get(k) for k in (*updates, *remove)}
    try:
        for key in remove:
            os.environ.pop(key, None)
        os.environ.update(updates)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TestHexSttWrapper(unittest.TestCase):
    def run_wrapper(self, args, env=None):
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, timeout=30, env=run_env)

    def test_success_passes_path_safely_and_prints_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "-clip with space.wav"
            audio.write_bytes(b"RIFF")
            args_file = tmp / "args.json"
            fake = write_shim(tmp / "hex", f"""
import json, sys
open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": "click at 42,77"}}))
""")
            r = self.run_wrapper(["--hex", str(fake), str(audio)])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "click at 42,77\n")
            self.assertEqual(r.stderr, "")
            self.assertEqual(json.loads(args_file.read_text()),
                             ["transcribe", "--json", "--", str(audio)])

    def test_model_and_language_flags_are_forwarded(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            args_file = tmp / "args.json"
            fake = write_shim(tmp / "hex", f"""
import json, sys
open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{"version": 6, "status": "transcript", "text": "ok"}}))
""")
            r = self.run_wrapper([
                "--hex", str(fake), "--model", "parakeet_unified_en",
                "--language", "en", str(audio)])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "ok\n")
            self.assertEqual(json.loads(args_file.read_text()), [
                "transcribe", "--json", "--model", "parakeet_unified_en",
                "--language", "en", "--", str(audio)])

    def test_json_error_is_reported_with_code_and_message(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            fake = write_shim(tmp / "hex", """
import json, sys
print(json.dumps({"version": 6, "status": "error",
                  "code": "model-unavailable",
                  "message": "`parakeet_v3` isn't downloaded"}))
sys.exit(1)
""")
            r = self.run_wrapper(["--hex", str(fake), str(audio)])
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, "")
            self.assertIn("model-unavailable", r.stderr)
            self.assertIn("isn't downloaded", r.stderr)

    def test_missing_hex_on_path_is_clear(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "a.wav"
            audio.write_bytes(b"RIFF")
            env = {"PATH": "", "HEX_BIN": ""}
            r = self.run_wrapper([str(audio)], env=env)
            self.assertEqual(r.returncode, 1)
            self.assertIn("hex CLI not found", r.stderr)

    def test_missing_audio_fails_before_running_hex(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_wrapper(
                ["--hex", str(Path(d) / "no-such-hex"),
                 str(Path(d) / "missing.wav")])
            self.assertEqual(r.returncode, 1)
            self.assertIn("audio file not found", r.stderr)

    def test_script_works_from_another_working_directory(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            fake = write_shim(tmp / "hex", """
import json
print(json.dumps({"version": 6, "status": "transcript",
                   "text": "from anywhere"}))
""")
            r = subprocess.run(
                [sys.executable, str(SCRIPT), "--hex", str(fake), str(audio)],
                capture_output=True, text=True, timeout=30, cwd=d)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "from anywhere\n")


class TestHexSttPackage(unittest.TestCase):
    def test_transcribe_success_and_exact_argv(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "-clip with space.wav"
            audio.write_bytes(b"RIFF")
            args_file = tmp / "args.json"
            fake = write_shim(tmp / "hex", f"""
import json, sys
open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": " click at 42,77 "}}))
""")
            text = hex_stt.transcribe(audio, hex_bin=str(fake))
            self.assertEqual(text, "click at 42,77")
            self.assertEqual(json.loads(args_file.read_text()),
                             ["transcribe", "--json", "--", str(audio)])

    def test_env_hex_bin_and_model_override(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            args_file = tmp / "args.json"
            fake = write_shim(tmp / "hex", f"""
import json, sys
open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{"version": 6, "status": "transcript", "text": "ok"}}))
""")
            with patched_env({"HEX_BIN": str(fake),
                              "HEX_STT_MODEL": "parakeet_unified_en"},
                             remove=()):
                text = hex_stt.transcribe(audio)
            self.assertEqual(text, "ok")
            self.assertEqual(json.loads(args_file.read_text()), [
                "transcribe", "--json", "--model", "parakeet_unified_en",
                "--", str(audio)])

    def test_error_status_plain_failure_and_bounded_output(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            err = write_shim(tmp / "hex-err", """
import json
print(json.dumps({"version": 6, "status": "error",
                  "code": "model-unavailable",
                  "message": "`parakeet_v3` isn't downloaded"}))
raise SystemExit(1)
""")
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(err))
            self.assertIn("model-unavailable", str(ctx.exception))
            self.assertIn("isn't downloaded", str(ctx.exception))
            noisy = write_shim(tmp / "hex-noisy", """
import sys
sys.stderr.write("x" * 200000)
raise SystemExit(2)
""")
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(noisy))
            self.assertIn("hex transcribe failed", str(ctx.exception))
            self.assertLess(len(str(ctx.exception)), 400)

    def test_error_details_are_redacted_and_bounded(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            secret = "sk-supersecretvalue1234567890"
            structured = write_shim(tmp / "hex-secret", f"""
import json
print(json.dumps({{"version": 6, "status": "error",
                  "code": "auth-error",
                  "message": "failed token {secret} " + "x" * 5000}}))
raise SystemExit(1)
""")
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(structured))
            msg = str(ctx.exception)
            self.assertIn("auth-error", msg)
            self.assertNotIn(secret, msg)
            self.assertIn("[redacted]", msg)
            self.assertLessEqual(len(msg), 400)
            plain = write_shim(tmp / "hex-plain", f"""
import sys
sys.stderr.write("Authorization: Bearer {secret} " + "y" * 5000)
raise SystemExit(2)
""")
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(plain))
            msg = str(ctx.exception)
            self.assertIn("exit code 2", msg)
            self.assertNotIn(secret, msg)
            self.assertIn("[redacted]", msg)
            self.assertLess(len(msg), 400)

    def test_busy_error_retries_then_succeeds(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            count_file = tmp / "count.txt"
            fake = write_shim(tmp / "hex-busy-then-ok", f"""
import json, pathlib, sys
p = pathlib.Path({str(count_file)!r})
n = int(p.read_text()) if p.exists() else 0
p.write_text(str(n + 1))
if n == 0:
    print(json.dumps({{"status": "error", "code": "busy",
                        "message": "Hex is busy with another transcription; try again"}}))
    raise SystemExit(1)
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": "after busy"}}))
""")
            sleeps = []
            text = hex_stt.transcribe(
                audio, hex_bin=str(fake), busy_retries=2,
                busy_backoff=0.2, sleep=sleeps.append)
            self.assertEqual(text, "after busy")
            self.assertEqual(int(count_file.read_text()), 2)
            self.assertEqual(sleeps, [0.2])

    def test_busy_error_fails_after_bounded_attempts(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            count_file = tmp / "count.txt"
            fake = write_shim(tmp / "hex-always-busy", f"""
import json, pathlib
p = pathlib.Path({str(count_file)!r})
n = int(p.read_text()) if p.exists() else 0
p.write_text(str(n + 1))
print(json.dumps({{"status": "error", "code": "busy",
                    "message": "Hex is busy with another transcription; try again"}}))
raise SystemExit(1)
""")
            sleeps = []
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(
                    audio, hex_bin=str(fake), busy_retries=2,
                    busy_backoff=0.2, sleep=sleeps.append)
            self.assertIn("busy", str(ctx.exception).lower())
            self.assertIn("3 attempts", str(ctx.exception))
            self.assertEqual(int(count_file.read_text()), 3)
            self.assertEqual(sleeps, [0.2, 0.2])

    def test_timeout_default_and_env_resolution(self):
        from openskydive import hex_stt
        self.assertEqual(hex_stt.DEFAULT_TIMEOUT, 30.0)
        with patched_env({}, remove=("OPENSKYDIVE_HEX_TIMEOUT",)):
            self.assertEqual(hex_stt.resolve_timeout(), 30.0)
        with patched_env({"OPENSKYDIVE_HEX_TIMEOUT": "1.5"}):
            self.assertEqual(hex_stt.resolve_timeout(), 1.5)
            self.assertEqual(hex_stt.resolve_timeout(default=15.0), 1.5)
            self.assertEqual(hex_stt.resolve_timeout(timeout=0.3), 0.3)
        with patched_env({"OPENSKYDIVE_HEX_TIMEOUT": "not-a-number"}):
            self.assertEqual(hex_stt.resolve_timeout(), 30.0)
            self.assertEqual(hex_stt.resolve_timeout(default=15.0), 15.0)

    def test_timeout_is_clear(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            slow = write_shim(tmp / "hex-slow", """
import time
time.sleep(2)
""")
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(slow), timeout=0.2)
            self.assertIn("timed out", str(ctx.exception))

    def test_missing_audio_and_missing_hex(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(tmp / "missing.wav",
                                   hex_bin=str(tmp / "no-such-hex"))
            self.assertIn("audio file not found", str(ctx.exception))
            audio = tmp / "a.wav"
            audio.write_bytes(b"RIFF")
            fake = write_shim(tmp / "hex", """
import json
print(json.dumps({"version": 6, "status": "transcript", "text": "x"}))
""")
            with patched_env({"PATH": "", "HEX_BIN": ""}):
                with self.assertRaises(RuntimeError) as ctx:
                    hex_stt.transcribe(audio)
            self.assertIn("hex CLI not found", str(ctx.exception))
            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe(audio, hex_bin=str(tmp / "nope"))
            self.assertIn("hex CLI not found", str(ctx.exception))

    def test_availability_uses_hex_models_dir_and_known_speech_names(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            fake = write_shim(tmp / "bin/hex", "pass\n")
            models = tmp / "models"
            models.mkdir()
            (models / "silero-vad-v6.2-F32.gguf").write_bytes(b"gguf")
            (models / "llama-3-8b.gguf").write_bytes(b"gguf")
            (models / "custom.gguf").write_bytes(b"gguf")
            env = {"PATH": str(tmp / "bin"), "HEX_MODELS_DIR": str(models)}
            remove = ("HEX_BIN", "XDG_DATA_HOME")
            with patched_env(env, remove):
                self.assertIsNone(hex_stt.local_model_file())
                self.assertFalse(hex_stt.is_available())
                (models / "parakeet-unified-en-0.6b-Q8_0.gguf").write_bytes(
                    b"gguf")
                self.assertEqual(hex_stt.local_model_file().name,
                                 hex_stt.DEFAULT_MODEL_FILE)
                self.assertTrue(hex_stt.is_available())
                self.assertEqual(hex_stt.find_hex(), str(fake))
                self.assertIn("Parakeet Unified English",
                              hex_stt.backend_label())
            xdg = tmp / "xdg"
            xmodels = xdg / "hex/models"
            xmodels.mkdir(parents=True)
            (xmodels / "llama-custom.gguf").write_bytes(b"gguf")
            env2 = {"PATH": str(tmp / "bin"), "XDG_DATA_HOME": str(xdg)}
            with patched_env(env2, ("HEX_BIN", "HEX_MODELS_DIR")):
                self.assertIsNone(hex_stt.local_model_file())
                self.assertFalse(hex_stt.is_available())
                (xmodels / "parakeet-custom.gguf").write_bytes(b"gguf")
                self.assertEqual(hex_stt.local_model_file().name,
                                 "parakeet-custom.gguf")
                self.assertTrue(hex_stt.is_available())
            with patched_env(env2, ("HEX_BIN", "HEX_MODELS_DIR")):
                os.environ["PATH"] = ""
                self.assertFalse(hex_stt.is_available())

    def test_repeated_discovery_checks_log_only_on_state_change(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            fake = write_shim(tmp / "bin/hex", "pass\n")
            models = tmp / "models"
            models.mkdir()
            model = models / hex_stt.DEFAULT_MODEL_FILE
            model.write_bytes(b"gguf")
            env = {"PATH": str(tmp / "bin"),
                   "HEX_MODELS_DIR": str(models)}
            log_state = object()
            with patched_env(env, ("HEX_BIN", "XDG_DATA_HOME")), \
                    mock.patch.object(hex_stt, "_logging_active",
                                      return_value=True), \
                    mock.patch.object(hex_stt._logging_utils,
                                      "get_logging_state",
                                      return_value=log_state), \
                    mock.patch.object(hex_stt,
                                      "_log_stt_event") as log:
                for _ in range(20):
                    self.assertEqual(hex_stt.find_hex(), str(fake))
                    self.assertEqual(hex_stt.local_model_file(), model)
                    self.assertTrue(hex_stt.is_available())
                names = [call.args[0] for call in log.call_args_list]
                self.assertEqual(names.count("hex_discovery"), 1)
                self.assertEqual(names.count("model_discovery"), 1)
                self.assertEqual(names.count("availability"), 1)
                # A real state change is still recorded.
                model.unlink()
                self.assertFalse(hex_stt.is_available())
                names = [call.args[0] for call in log.call_args_list]
                self.assertEqual(names.count("availability"), 2)
                self.assertEqual(names.count("model_discovery"), 2)

    def test_transcribe_pcm_writes_wav_deletes_temp_and_handles_failure(self):
        from openskydive import hex_stt
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            args_file = tmp / "args.json"
            info_file = tmp / "wav.json"
            fake = write_shim(tmp / "hex", f"""
import json, sys, wave
args = sys.argv[1:]
open({str(args_file)!r}, "w").write(json.dumps(args))
with wave.open(args[-1], "rb") as w:
    info = [w.getnchannels(), w.getsampwidth(), w.getframerate(),
            w.getnframes()]
open({str(info_file)!r}, "w").write(json.dumps(info))
print(json.dumps({{"version": 6, "status": "transcript",
                    "text": "hello"}}))
""")
            paths = []
            pcm = b"\x00\x10" * 800
            text = hex_stt.transcribe_pcm(
                pcm, hex_bin=str(fake), on_temp_path=paths.append)
            self.assertEqual(text, "hello")
            self.assertEqual(len(paths), 1)
            self.assertFalse(os.path.exists(paths[0]))
            self.assertEqual(json.loads(args_file.read_text()),
                             ["transcribe", "--json", "--", paths[0]])
            self.assertEqual(json.loads(info_file.read_text()),
                             [1, 2, 16000, 800])
            bad = write_shim(tmp / "hex-bad", """
import sys
sys.stderr.write("boom")
raise SystemExit(1)
""")
            paths2 = []
            with self.assertRaises(RuntimeError):
                hex_stt.transcribe_pcm(pcm, hex_bin=str(bad),
                                       on_temp_path=paths2.append)
            self.assertFalse(os.path.exists(paths2[0]))
            paths3 = []

            def raising_callback(path):
                paths3.append(path)
                raise RuntimeError("callback boom")

            with self.assertRaises(RuntimeError) as ctx:
                hex_stt.transcribe_pcm(
                    pcm, hex_bin=str(fake), on_temp_path=raising_callback)
            self.assertIn("callback boom", str(ctx.exception))
            self.assertEqual(len(paths3), 1)
            self.assertFalse(os.path.exists(paths3[0]))


if __name__ == "__main__":
    unittest.main()
