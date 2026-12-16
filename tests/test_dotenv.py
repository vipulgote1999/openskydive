"""Tests for safe local .env loading in settings.py.

Tests never read or touch the repository's real .env; every scenario uses a
temporary file and restores environment/logging state afterwards.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openskydive import logging_utils as lu
from openskydive import settings as settings_store

_ENV_KEYS = (
    "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "OPENSKYDIVE_LOG_DIR", "OPENSKYDIVE_LOG_BODIES", "OPENSKYDIVE_CONFIG",
    "OPENSKYDIVE_NO_OPENCODE_AUTH", "OPENSKYDIVE_NO_DOTENV",
    "OPENSKYDIVE_ENV_FILE", "OPENCODE_API_KEY", "OPENAI_API_KEY",
    "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENSKYDIVE_MODEL",
    "OPENSKYDIVE_BACKEND", "OPENSKYDIVE_DEXTER_WS_URL",
    "OPENSKYDIVE_VERIFIER", "OPENSKYDIVE_DECIDER", "OPENSKYDIVE_GUI_STT",
    "OPENSKYDIVE_REASONING_EFFORT", "OPENSKYDIVE_STREAM",
    "OPENSKYDIVE_ALLOW_MOCK", "OLLAYA_API_KEY", "OPENSKYDIVE_OLLAYA_MODEL",
    "OPENSKYDIVE_OLLAYA_URL", "OPENSKYDIVE_OLLAYA_TIMEOUT",
    "OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD", "PATH", "LD_PRELOAD",
    "PYTHONPATH",
)


class TestDotenv(unittest.TestCase):
    def setUp(self):
        lu.shutdown_logging()
        self._tmp = tempfile.TemporaryDirectory(prefix="osk-dotenv-")
        self.tmp = Path(self._tmp.name)
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        self._saved_cwd = os.getcwd()
        self._saved_autoload = settings_store._DOTENV_AUTOLOAD_DONE
        settings_store._DOTENV_AUTOLOAD_DONE = False
        clean = {
            "HOME": str(self.tmp / "home"),
            "OPENSKYDIVE_LOG_DIR": str(self.tmp / "env-logs"),
            "OPENSKYDIVE_CONFIG": str(self.tmp / "config.json"),
            "OPENSKYDIVE_NO_OPENCODE_AUTH": "1",
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "XDG_DATA_HOME": str(self.tmp / "xdg-data"),
        }
        for key in _ENV_KEYS:
            if key in clean:
                continue
            if key in ("PATH",):
                os.environ[key] = "/usr/bin:/bin"
            else:
                os.environ.pop(key, None)
        os.environ.update(clean)
        self.state = None

    def tearDown(self):
        try:
            lu.shutdown_logging()
        finally:
            try:
                os.chdir(self._saved_cwd)
            except Exception:
                pass
            settings_store._DOTENV_AUTOLOAD_DONE = self._saved_autoload
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self._tmp.cleanup()

    def configure(self):
        self.state = lu.configure_logging(
            log_dir=self.tmp / "logs", log_bodies=True,
            console_level=logging.CRITICAL, argv=[])
        self.assertTrue(self.state.enabled)
        return self.state

    def _write(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _raw_logs(self) -> str:
        text = ""
        for path in (self.state.jsonl_path, self.state.text_path):
            if path.exists():
                text += path.read_text(encoding="utf-8")
        return text

    def test_parse_quotes_comments_export_malformed_and_allowlist(self):
        self.configure()
        env_file = self._write(".env", "\n".join([
            "# a comment",
            "",
            'export OPENAI_MODEL="deepseek-v4.1-flash"',
            "OPENCODE_API_KEY='sk-dotenv-secret-1234567890'",
            "OPENAI_BASE_URL=https://example.com/v1  # inline comment",
            "OPENSKYDIVE_STREAM=1",
            'OPENAI_API_KEY="line1\\nline\\"two"',
            'OPENSKYDIVE_DEXTER_WS_URL="ws://127.0.0.1:8765/ws" # after',
            "not a pair",
            "BAD KEY=value",
            'PATH="/tmp/evil"',
            "LD_PRELOAD=/tmp/evil.so",
            "PYTHONPATH=/tmp/evil",
            "OPENSKYDIVE_GUI_STT=hex",
            "export   OPENSKYDIVE_BACKEND=planned",
        ]) + "\n")
        loaded = settings_store.load_dotenv(env_file, force=True)
        self.assertEqual(loaded, [
            "OPENAI_MODEL", "OPENCODE_API_KEY", "OPENAI_BASE_URL",
            "OPENSKYDIVE_STREAM", "OPENAI_API_KEY",
            "OPENSKYDIVE_DEXTER_WS_URL", "OPENSKYDIVE_GUI_STT",
            "OPENSKYDIVE_BACKEND",
        ])
        self.assertEqual(os.environ["OPENAI_MODEL"], "deepseek-v4.1-flash")
        self.assertEqual(os.environ["OPENCODE_API_KEY"],
                         "sk-dotenv-secret-1234567890")
        self.assertEqual(os.environ["OPENAI_BASE_URL"],
                         "https://example.com/v1")
        self.assertEqual(os.environ["OPENSKYDIVE_STREAM"], "1")
        self.assertEqual(os.environ["OPENAI_API_KEY"], 'line1\nline"two')
        self.assertEqual(os.environ["OPENSKYDIVE_DEXTER_WS_URL"],
                         "ws://127.0.0.1:8765/ws")
        self.assertEqual(os.environ["OPENSKYDIVE_GUI_STT"], "hex")
        self.assertEqual(os.environ["OPENSKYDIVE_BACKEND"], "planned")
        # Dangerous keys and malformed lines were ignored.
        self.assertEqual(os.environ["PATH"], "/usr/bin:/bin")
        self.assertNotIn("LD_PRELOAD", os.environ)
        self.assertNotIn("PYTHONPATH", os.environ)
        # Returned list contains key names only and logs contain no values.
        self.assertTrue(all("secret" not in name.lower() for name in loaded))
        raw = self._raw_logs()
        for secret in ("sk-dotenv-secret-1234567890", "line1", "deepseek-v4.1-flash"):
            self.assertNotIn(secret, raw)
            self.assertNotIn(secret, json.dumps(loaded))
        records = [
            json.loads(line)
            for line in self.state.jsonl_path.read_text(
                encoding="utf-8").splitlines() if line.strip()
        ]
        event = next(r for r in records if r["event"] == "dotenv_loaded")
        self.assertIn("OPENCODE_API_KEY", event["data"]["loaded_keys"])
        self.assertNotIn("PATH", event["data"]["loaded_keys"])
        self.assertIn("PATH", event["data"]["ignored_keys"])

    def test_no_override_override_unittest_skip_and_opt_out(self):
        env_file = self._write(".env", "\n".join([
            "OPENAI_MODEL=from-file",
            "OPENSKYDIVE_STREAM=0",
        ]) + "\n")
        os.environ["OPENAI_MODEL"] = "existing"
        os.environ["OPENSKYDIVE_STREAM"] = ""
        loaded = settings_store.load_dotenv(env_file, force=True)
        self.assertEqual(loaded, ["OPENSKYDIVE_STREAM"])
        self.assertEqual(os.environ["OPENAI_MODEL"], "existing")
        self.assertEqual(os.environ["OPENSKYDIVE_STREAM"], "0")

        loaded = settings_store.load_dotenv(env_file, override=True, force=True)
        self.assertIn("OPENAI_MODEL", loaded)
        self.assertEqual(os.environ["OPENAI_MODEL"], "from-file")

        # Under unittest, automatic (force=False) loading is skipped.
        os.environ["OPENAI_MODEL"] = "existing-2"
        loaded = settings_store.load_dotenv(env_file)
        self.assertEqual(loaded, [])
        self.assertEqual(os.environ["OPENAI_MODEL"], "existing-2")

        # Explicit opt-out always wins, even with force=True.
        os.environ["OPENSKYDIVE_NO_DOTENV"] = "1"
        loaded = settings_store.load_dotenv(env_file, force=True)
        self.assertEqual(loaded, [])
        self.assertEqual(os.environ["OPENAI_MODEL"], "existing-2")
        self.assertEqual(os.environ["OPENSKYDIVE_STREAM"], "0")

    def test_path_resolution_env_file_cwd_and_forced_fallback(self):
        env_file = self._write("custom.env", "OPENSKYDIVE_MODEL=from-envfile\n")
        os.environ["OPENSKYDIVE_ENV_FILE"] = str(env_file)
        try:
            loaded = settings_store.load_dotenv(force=True)
            self.assertEqual(loaded, ["OPENSKYDIVE_MODEL"])
            self.assertEqual(os.environ["OPENSKYDIVE_MODEL"], "from-envfile")
        finally:
            os.environ.pop("OPENSKYDIVE_ENV_FILE", None)
            os.environ.pop("OPENSKYDIVE_MODEL", None)

        # Default search: cwd .env first (production path with force).
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        (cwd / ".env").write_text("OPENAI_MODEL=cwd-model\n", encoding="utf-8")
        os.chdir(cwd)
        os.environ.pop("OPENSKYDIVE_ENV_FILE", None)
        loaded = settings_store.load_dotenv(force=True)
        self.assertEqual(loaded, ["OPENAI_MODEL"])
        self.assertEqual(os.environ["OPENAI_MODEL"], "cwd-model")
        candidates = settings_store.dotenv_search_paths()
        self.assertEqual(candidates[0], cwd / ".env")
        repo_candidate = (Path(settings_store.__file__).resolve().parent.parent
                          / ".env")
        self.assertIn(repo_candidate, candidates)
        os.environ.pop("OPENAI_MODEL", None)

        # Forced fallback to the second (repo-root-equivalent) candidate,
        # mocked to a temp file so the real repository .env is never read.
        fallback = self._write("repo-root.env",
                               "OPENSKYDIVE_DECIDER=local\n")
        with mock.patch.object(settings_store, "dotenv_search_paths",
                               return_value=[self.tmp / "missing.env",
                                             fallback]):
            loaded = settings_store.load_dotenv(force=True)
        self.assertEqual(loaded, ["OPENSKYDIVE_DECIDER"])
        self.assertEqual(os.environ["OPENSKYDIVE_DECIDER"], "local")

    def test_automatic_entrypoints_skip_under_unittest_and_no_env_copy(self):
        self.configure()
        cwd = self.tmp / "cwd-auto"
        cwd.mkdir()
        secret = "sk-auto-dotenv-secret-1234567890"
        (cwd / ".env").write_text(
            f"OPENCODE_API_KEY={secret}\nOPENAI_MODEL=auto-model\n",
            encoding="utf-8")
        os.chdir(cwd)
        os.environ.pop("OPENSKYDIVE_ENV_FILE", None)
        os.environ.pop("OPENSKYDIVE_NO_DOTENV", None)
        settings_store._DOTENV_AUTOLOAD_DONE = False
        # Automatic entrypoint under unittest must not read the .env file.
        config_path = self.tmp / "config.json"
        data = settings_store.load_settings(path=config_path)
        self.assertEqual(data["model"], settings_store.DEFAULT_MODEL)
        self.assertNotIn("OPENCODE_API_KEY", os.environ)
        self.assertNotIn("OPENAI_MODEL", os.environ)
        self.assertTrue(settings_store._DOTENV_AUTOLOAD_DONE)

        # Forced explicit loading works, but saving settings never copies
        # env-only secrets into config.json or logs.
        loaded = settings_store.load_dotenv(cwd / ".env", force=True)
        self.assertEqual(set(loaded), {"OPENCODE_API_KEY", "OPENAI_MODEL"})
        self.assertEqual(os.environ["OPENCODE_API_KEY"], secret)
        saved = settings_store.save_settings(
            settings_store.load_settings(path=config_path), path=config_path)
        self.assertEqual(saved["api_key"], "")
        self.assertNotIn(secret, config_path.read_text(encoding="utf-8"))
        raw = self._raw_logs()
        self.assertNotIn(secret, raw)
        self.assertNotIn(secret, json.dumps(saved))
        self.assertNotIn(secret, json.dumps(loaded))


if __name__ == "__main__":
    unittest.main()
