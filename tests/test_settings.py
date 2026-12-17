import io
import json
import os
import stat
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openskydive import settings as settings_store
from openskydive.settings import (
    DEFAULT_MODEL,
    DEFAULT_SETTINGS,
    OPENCODE_GO_BASE_URL,
    SettingsError,
    build_components,
    build_provider,
    effective_settings,
    fetch_models,
    load_settings,
    models_with_fallback,
    safe_settings,
    save_settings,
    validate_update,
)


def isolated_env(config_path: Path, **extra):
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("OPENAI_", "OPENCODE_", "OPENSKYDIVE_"))
    }
    env["OPENSKYDIVE_CONFIG"] = str(config_path)
    env["OPENSKYDIVE_NO_OPENCODE_AUTH"] = "1"
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class TestSettingsStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_include_opencode_go_deepseek(self):
        with isolated_env(self.path):
            data = load_settings()
            self.assertEqual(data["backend"], "auto")
            self.assertEqual(data["provider_preset"], "opencode-go")
            self.assertEqual(data["base_url"], OPENCODE_GO_BASE_URL)
            self.assertEqual(data["model"], DEFAULT_MODEL)
            self.assertEqual(data["reasoning_effort"], "none")
            self.assertIs(data["stream"], True)
            self.assertIs(data["allow_mock"], False)
            self.assertEqual(data["api_key"], "")

    def test_save_is_atomic_private_and_roundtrips(self):
        with isolated_env(self.path):
            secret = "sk-supersecretkey1234567890"
            saved = save_settings({
                "backend": "openai-compatible",
                "base_url": "https://api.example.com/v1/",
                "api_key": secret,
                "model": "deepseek-v4.1-flash",
                "reasoning_effort": "minimal",
                "stream": False,
                "dexter_url": "ws://127.0.0.1:19999/ws",
                "verifier": "heuristic",
                "verifier_model": "",
                "decider": "ollaya:decima:small",
                "decider_model": "",
                "stt": "whisper",
                "allow_mock": False,
            })
            self.assertEqual(saved["api_key"], secret)
            self.assertEqual(saved["base_url"], "https://api.example.com/v1")
            mode = stat.S_IMODE(os.stat(self.path).st_mode)
            self.assertEqual(mode & 0o077, 0)
            raw = self.path.read_text()
            self.assertIn(secret, raw)  # stored privately, not in safe view
            self.assertEqual(load_settings()["model"], "deepseek-v4.1-flash")
            self.assertEqual(load_settings()["stream"], False)
            # No leftover temp files.
            self.assertEqual([p.name for p in self.dir.iterdir()],
                             ["config.json"])

    def test_corrupt_or_oversized_file_degrades_to_defaults(self):
        self.path.write_text("{not json")
        with isolated_env(self.path):
            self.assertEqual(load_settings()["model"], DEFAULT_MODEL)
        self.path.write_bytes(b"x" * (settings_store.MAX_SETTINGS_BYTES + 10))
        with isolated_env(self.path):
            self.assertEqual(load_settings()["backend"], "auto")

    def test_validation_rejects_bad_fields_and_types(self):
        cases = [
            {"unknown": "x"},
            {"backend": 5},
            {"backend": "nope"},
            {"provider_preset": "nope"},
            {"base_url": "ftp://example.com"},
            {"base_url": "https://user:pass@example.com/v1"},
            {"base_url": "not a url"},
            {"model": "bad model"},
            {"reasoning_effort": "extreme"},
            {"stream": "true"},
            {"stream": 1},
            {"allow_mock": 1},
            {"dexter_url": "wss://example.com/ws"},
            {"dexter_url": "ws://10.0.0.1:8765/ws"},
            {"dexter_url": "ws://user:pass@127.0.0.1:8765/ws"},
            {"verifier": "bogus"},
            {"verifier": "openai-compatible:"},
            {"decider": "bogus"},
            {"decider": "ollaya:"},
            {"stt": "vosk"},
            {"api_key": 123},
            {"api_key": "bad\nkey"},
            {"clear_api_key": "yes"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(SettingsError):
                    validate_update(payload, current=dict(DEFAULT_SETTINGS))

    def test_aliases_and_api_key_preservation_and_clearing(self):
        current = dict(DEFAULT_SETTINGS, api_key="sk-existing-key-123456")
        merged = validate_update({
            "backend": "openai-compatible",
            "providerPreset": "openai-compatible",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "",
            "model": "m1",
            "reasoningEffort": "max",
            "dexterUrl": "ws://localhost:8765/ws",
            "verifierModel": "vm1",
            "deciderModel": "laya:multilingual",
            "sttBackend": "hex",
        }, current=current)
        self.assertEqual(merged["api_key"], "sk-existing-key-123456")
        self.assertEqual(merged["reasoning_effort"], "max")
        self.assertEqual(merged["stt"], "hex")
        self.assertEqual(merged["verifier_model"], "vm1")
        self.assertEqual(merged["decider_model"], "laya:multilingual")
        cleared = validate_update({"clear_api_key": True}, current=current)
        self.assertEqual(cleared["api_key"], "")
        replaced = validate_update({"api_key": "sk-new-key-abcdefgh"},
                                   current=current)
        self.assertEqual(replaced["api_key"], "sk-new-key-abcdefgh")

    def test_safe_settings_never_exposes_raw_key(self):
        secret = "sk-ultra-secret-value-987654321"
        with isolated_env(self.path, OPENAI_API_KEY=secret):
            data = safe_settings(dict(DEFAULT_SETTINGS, api_key=secret))
            text = json.dumps(data)
            self.assertNotIn(secret, text)
            self.assertNotIn("sk-ultra", text)
            self.assertNotIn("api_key", data)
            self.assertTrue(data["hasApiKey"])
            self.assertEqual(data["apiKeyMasked"], "••••••••")
            self.assertEqual(data["apiKeySource"], "saved")

    def test_safe_settings_env_and_auto_auth_sources(self):
        with isolated_env(self.path, OPENAI_API_KEY="sk-env-key-123456"):
            data = safe_settings(dict(DEFAULT_SETTINGS))
            self.assertTrue(data["hasApiKey"])
            self.assertEqual(data["apiKeySource"], "env")
            self.assertNotIn("sk-env", json.dumps(data))
        auto_token = "opencode-oauth-token-supersecret"
        with isolated_env(self.path):
            with mock.patch.object(settings_store, "load_opencode_go_key",
                                   return_value=(auto_token,
                                                 "opencode-auth:opencode.oauth")):
                data = safe_settings(dict(DEFAULT_SETTINGS))
                self.assertTrue(data["hasApiKey"])
                self.assertEqual(data["apiKeySource"], "opencode-auth")
                self.assertNotIn(auto_token, json.dumps(data))
                self.assertNotIn("opencode-oauth", json.dumps(data))

    def test_env_and_cli_precedence(self):
        saved = dict(DEFAULT_SETTINGS)
        saved.update(backend="mock", model="saved-model", base_url="https://saved.example/v1")
        with isolated_env(
                self.path,
                OPENAI_API_KEY="sk-env-key-123456",
                OPENAI_MODEL="env-model",
                OPENAI_BASE_URL="https://env.example/v1",
                OPENSKYDIVE_BACKEND="openai-compatible",
                OPENSKYDIVE_VERIFIER="heuristic",
                OPENSKYDIVE_DECIDER="local",
                OPENSKYDIVE_GUI_STT="whisper"):
            eff = effective_settings({}, saved=saved)
            self.assertEqual(eff["api_key"], "sk-env-key-123456")
            self.assertEqual(eff["backend"], "openai-compatible")
            self.assertEqual(eff["model"], "env-model")
            self.assertEqual(eff["base_url"], "https://env.example/v1")
            self.assertEqual(eff["verifier"], "heuristic")
            self.assertEqual(eff["decider"], "local")
            self.assertEqual(eff["stt"], "whisper")
            eff2 = effective_settings({
                "backend": "mock",
                "model": "cli-model",
                "base_url": "https://cli.example/v1",
                "verifier": "off",
                "decider": "local",
            }, saved=saved)
            self.assertEqual(eff2["backend"], "mock")
            self.assertEqual(eff2["model"], "cli-model")
            self.assertEqual(eff2["base_url"], "https://cli.example/v1")
            self.assertEqual(eff2["verifier"], "off")

    def test_build_provider_uses_fake_opencode_auth_and_options(self):
        token = "opencode-oauth-token-supersecret"
        captured = {}

        class FakeProvider:
            name = "openai-compatible"
            model = "deepseek-v4.1-flash"
            stream = True
            reasoning_effort = "none"

        def fake_resolve(kind):
            captured["kind"] = kind
            captured["env"] = {
                "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
                "OPENAI_BASE_URL": os.environ.get("OPENAI_BASE_URL"),
                "OPENAI_MODEL": os.environ.get("OPENAI_MODEL"),
                "OPENSKYDIVE_DEXTER_WS_URL":
                    os.environ.get("OPENSKYDIVE_DEXTER_WS_URL"),
            }
            return FakeProvider(), "openai-compatible provider (test)"

        with isolated_env(self.path):
            with mock.patch.object(settings_store, "load_opencode_go_key",
                                   return_value=(token,
                                                 "opencode-auth:opencode.oauth")):
                with mock.patch.object(settings_store, "resolve_provider",
                                       side_effect=fake_resolve):
                    with mock.patch.object(settings_store, "_dexter_reachable",
                                           return_value=False):
                        provider, notice = build_provider(
                            dict(DEFAULT_SETTINGS,
                                 reasoning_effort="none", stream=True))
        self.assertEqual(captured["kind"], "openai-compatible")
        self.assertEqual(captured["env"]["OPENAI_API_KEY"], token)
        self.assertEqual(captured["env"]["OPENAI_BASE_URL"],
                         OPENCODE_GO_BASE_URL)
        self.assertEqual(captured["env"]["OPENAI_MODEL"], DEFAULT_MODEL)
        self.assertEqual(provider.stream, True)
        self.assertEqual(provider.reasoning_effort, "none")
        self.assertNotIn(token, notice)
        self.assertIn("OpenCode login", notice)

    def test_build_provider_auto_prefers_planned_when_dexter_usable(self):
        captured = {}

        class FakeProvider:
            name = "planned-hybrid"

        def fake_resolve(kind):
            captured["kind"] = kind
            captured["dexter"] = os.environ.get("OPENSKYDIVE_DEXTER_WS_URL")
            return FakeProvider(), "planned-hybrid provider (test)"

        with isolated_env(self.path):
            with mock.patch.object(settings_store, "resolve_api_key_with_source",
                                   return_value=("tok-key-123456", "saved")):
                with mock.patch.object(settings_store, "resolve_provider",
                                       side_effect=fake_resolve):
                    with mock.patch.object(settings_store, "_dexter_reachable",
                                           return_value=True):
                        _provider, notice = build_provider(
                            dict(DEFAULT_SETTINGS))
        self.assertEqual(captured["kind"], "planned")
        self.assertEqual(captured["dexter"], "ws://127.0.0.1:8765/ws")
        self.assertNotIn("tok-key", notice)

    def test_build_provider_auto_prefers_planned_for_managed_dexter(self):
        captured = {}

        class FakeProvider:
            name = "planned-hybrid"

        def fake_resolve(kind):
            captured["kind"] = kind
            return FakeProvider(), "planned-hybrid provider (test)"

        with isolated_env(self.path):
            with mock.patch.object(settings_store, "resolve_api_key_with_source",
                                   return_value=("tok-key-123456", "saved")):
                with mock.patch.object(settings_store, "resolve_provider",
                                       side_effect=fake_resolve):
                    with mock.patch.object(settings_store, "_dexter_reachable",
                                           return_value=False):
                        with mock.patch.object(settings_store, "_dexter_managed",
                                               return_value=True):
                            _provider, notice = build_provider(
                                dict(DEFAULT_SETTINGS,
                                     dexter_url="ws://127.0.0.1:18765/ws"))
        self.assertEqual(captured["kind"], "planned")
        self.assertNotIn("tok-key", notice)

    def test_build_provider_clean_no_key_no_auth_is_mock(self):
        with isolated_env(self.path):
            with mock.patch.object(settings_store, "load_opencode_go_key",
                                   return_value=None):
                provider, notice = build_provider(dict(DEFAULT_SETTINGS))
        self.assertEqual(provider.name, "mock")

    def test_live_apply_openai_provider_with_fake_transport(self):
        from openskydive.providers import OpenAICompatibleProvider

        captured = {}

        def transport(payload):
            captured["payload"] = payload
            return {"choices": [{"message": {"content":
                    '{"actions":[]}'}}]}

        fake_provider = OpenAICompatibleProvider(
            "sk-fake-transport-key-123456",
            base_url="https://api.example.com/v1", model="m1",
            transport=transport)
        session = SimpleNamespace(
            provider=SimpleNamespace(name="mock"),
            input_backend=None,
            config=SimpleNamespace(decider=None, verifier=None,
                                   mode="drive"))
        settings = dict(DEFAULT_SETTINGS, backend="openai-compatible",
                        base_url="https://api.example.com/v1",
                        api_key="sk-fake-transport-key-123456", model="m1")
        with isolated_env(self.path):
            with mock.patch.object(settings_store, "resolve_provider",
                                   return_value=(fake_provider,
                                                 "openai-compatible provider")):
                built = build_components(settings)
            settings_store.apply_to_session(session, settings, built)
        self.assertIs(session.provider, fake_provider)
        result = session.provider._http({"messages": []})
        self.assertIn("payload", captured)
        self.assertEqual(result["choices"][0]["message"]["content"],
                         '{"actions":[]}')

    def test_build_components_verifier_and_decider_defaults(self):
        settings = validate_update({
            "verifier": "openai-compatible",
            "decider": "openai-compatible",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-key-1234567890",
            "model": "planner-model",
        }, current=dict(DEFAULT_SETTINGS))
        with isolated_env(self.path):
            with mock.patch.object(settings_store, "resolve_provider",
                                   return_value=(SimpleNamespace(name="mock"),
                                                 "mock")):
                built = build_components(settings)
        self.assertEqual(built["verifier"].model, "planner-model")
        self.assertEqual(built["verifier"].base_url,
                         "https://api.example.com/v1")
        self.assertEqual(built["decider"].model, "planner-model")

    def test_ollaya_verifier_model_selects_local_model_and_planner_escalation(self):
        from openskydive.settings import build_verifier
        from openskydive.verify import (
            EscalatingVerifier, OllayaVerifier, OpenAICompatibleVerifier,
        )
        settings = dict(
            DEFAULT_SETTINGS,
            api_key="sk-key-1234567890",
            model="planner-model",
            verifier="ollaya",
            verifier_model="d1:custom-vision",
        )
        with isolated_env(self.path):
            v = build_verifier(settings)
        self.assertIsInstance(v, EscalatingVerifier)
        self.assertIsInstance(v.primary, OllayaVerifier)
        self.assertEqual(v.primary.model, "d1:custom-vision")
        self.assertEqual(v.backend, "ollaya:d1:custom-vision")
        self.assertIsInstance(v.fallback, OpenAICompatibleVerifier)
        self.assertEqual(v.fallback.model, "planner-model")

    def test_ollaya_verifier_blank_model_defaults_to_d1_3b_vision(self):
        from openskydive.settings import build_verifier
        from openskydive.verify import EscalatingVerifier, OllayaVerifier
        settings = dict(
            DEFAULT_SETTINGS,
            api_key="sk-key-1234567890",
            model="planner-model",
            verifier="ollaya",
            verifier_model="",
        )
        with isolated_env(self.path):
            v = build_verifier(settings)
        self.assertIsInstance(v, EscalatingVerifier)
        self.assertIsInstance(v.primary, OllayaVerifier)
        self.assertEqual(v.primary.model, "d1:3b-vision")
        self.assertEqual(v.fallback.model, "planner-model")

    def test_fetch_models_parses_ids_sends_auth_and_redacts_errors(self):
        captured = {}

        def transport(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["timeout"] = timeout
            return {"data": [
                {"id": "deepseek-v4.1-flash"},
                {"name": "gpt-6-luna"},
                "glm-5.3",
                {"id": "bad id"},
                {"id": "deepseek-v4.1-flash"},
            ]}

        models = fetch_models("https://opencode.ai/zen/go/v1/",
                              "sk-secret-key-123456",
                              transport=transport, timeout=2.5)
        self.assertEqual(models, ["deepseek-v4.1-flash", "gpt-6-luna", "glm-5.3"])
        self.assertEqual(captured["url"],
                         "https://opencode.ai/zen/go/v1/models")
        self.assertEqual(captured["timeout"], 2.5)
        headers = {k.lower(): v for k, v in captured["headers"].items()}
        self.assertEqual(headers.get("authorization"),
                         "Bearer sk-secret-key-123456")
        self.assertIn("x-opencode-session", headers)

        def boom(request, timeout):
            raise OSError("failed with key sk-secret-key-123456")

        with self.assertRaises(SettingsError) as ctx:
            fetch_models("https://opencode.ai/zen/go/v1",
                         "sk-secret-key-123456", transport=boom)
        self.assertNotIn("sk-secret-key-123456", str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))

        fallback = models_with_fallback("https://opencode.ai/zen/go/v1",
                                        "sk-secret-key-123456",
                                        transport=boom)
        self.assertTrue(fallback["fallback"])
        self.assertIn(DEFAULT_MODEL, fallback["models"])
        self.assertNotIn("sk-secret-key-123456", json.dumps(fallback))

    def test_fetch_models_rejects_bad_url(self):
        for url in ("ftp://example.com", "https://u:p@example.com/v1",
                    "https://user@example.com/v1"):
            with self.subTest(url=url):
                with self.assertRaises(SettingsError):
                    fetch_models(url, "sk-key-12345678",
                                 transport=lambda r, t: {"data": []})

    def test_dexter_connection_status_validates_and_reports(self):
        with isolated_env(self.path):
            bad = settings_store.dexter_connection_status(
                "ws://10.0.0.1:8765/ws")
            self.assertFalse(bad["ok"])
            self.assertFalse(bad["reachable"])
            with mock.patch("openskydive.server_lifecycle.port_ready",
                            return_value=True), \
                 mock.patch("openskydive.server_lifecycle.model_status",
                            return_value=("model loaded", "loaded")):
                ok = settings_store.dexter_connection_status(
                    "ws://127.0.0.1:8765/ws")
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["reachable"])
            self.assertEqual(ok["modelStatus"], "model loaded")


class _CliSession:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.config = kwargs["config"]
        self.provider = args[2] if len(args) > 2 else kwargs.get("provider")

    def stop(self):
        pass


def _cli_args(**overrides):
    import argparse
    values = dict(
        display_backend="synthetic", backend=None, overlay="headless",
        idle_unload_s=None, decider=None, verify=None,
        max_re_verifications=2, model=None, base_url=None,
        auto_confirm_risky=False, cursor_speed=1.0, retain_frames=False,
        output_dir="frames", takeover_timeout=None, max_seconds=None,
        announce=False, fps=None, provider_timeout_s=None, tier="default",
        mode="drive", instant_commands=True, gui=False, gui_backend="web",
        stream_frames=8, usage_limit_s=None, interruptible_plans=True,
    )
    values.update(overrides)
    return argparse.Namespace(**values)


class TestCliSettingsIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, args):
        import openskydive.cli as cli
        with mock.patch.object(cli, "AgentSession", _CliSession):
            return cli.build_session(args)

    def test_saved_config_used_when_cli_and_env_omit(self):
        save_settings({
            "backend": "openai-compatible",
            "provider_preset": "openai-compatible",
            "base_url": "https://saved.example.com/v1",
            "api_key": "sk-saved-key-123456789",
            "model": "saved-model",
            "reasoning_effort": "low",
            "stream": False,
            "verifier": "heuristic",
            "decider": "local",
        }, path=self.path)
        with isolated_env(self.path):
            session, _speech, notices = self._build(_cli_args())
            self.assertEqual(session.provider.name, "openai-compatible")
            self.assertEqual(session.provider.model, "saved-model")
            self.assertEqual(session.provider.base_url,
                             "https://saved.example.com/v1")
            self.assertEqual(session.provider.api_key,
                             "sk-saved-key-123456789")
            self.assertIs(getattr(session.provider, "stream"), False)
            self.assertEqual(session.provider.reasoning_effort, "low")
            self.assertEqual(session.config.verifier.name, "heuristic")
            self.assertEqual(session.config.decider.name, "local")
            joined = "\n".join(notices)
            self.assertNotIn("sk-saved-key", joined)

            # Environment overrides saved config.
            with mock.patch.dict(os.environ, {
                    "OPENAI_MODEL": "env-model",
                    "OPENAI_BASE_URL": "https://env.example.com/v1",
                    "OPENSKYDIVE_VERIFIER": "off",
            }):
                session2, _s2, _n2 = self._build(_cli_args())
                self.assertEqual(session2.provider.model, "env-model")
                self.assertEqual(session2.provider.base_url,
                                 "https://env.example.com/v1")
                self.assertIsNone(session2.config.verifier)

                # Explicit CLI overrides env/saved.
                session3, _s3, _n3 = self._build(_cli_args(
                    model="cli-model",
                    base_url="https://cli.example.com/v1",
                    verify="heuristic"))
                self.assertEqual(session3.provider.model, "cli-model")
                self.assertEqual(session3.provider.base_url,
                                 "https://cli.example.com/v1")
                self.assertEqual(session3.config.verifier.name, "heuristic")

    def test_auto_auth_reuse_defaults_opencode_go(self):
        token = "opencode-oauth-token-supersecret"
        with isolated_env(self.path):
            os.environ.pop("OPENSKYDIVE_NO_OPENCODE_AUTH", None)
            with mock.patch.object(settings_store, "load_opencode_go_key",
                                   return_value=(token,
                                                 "opencode-auth:opencode.oauth")):
                with mock.patch.object(settings_store, "_dexter_reachable",
                                       return_value=False):
                    session, _speech, notices = self._build(_cli_args(
                        backend="auto"))
        self.assertEqual(session.provider.name, "openai-compatible")
        self.assertEqual(session.provider.model, "deepseek-v4.1-flash")
        self.assertEqual(session.provider.base_url,
                         "https://opencode.ai/zen/go/v1")
        self.assertEqual(session.provider.api_key, token)
        self.assertEqual(session.provider.reasoning_effort, "none")
        self.assertIs(session.provider.stream, True)
        joined = "\n".join(notices)
        self.assertIn("OpenCode login", joined)
        self.assertNotIn(token, joined)

    def test_clean_no_key_no_auth_stays_mock_and_not_explicit(self):
        with isolated_env(self.path):
            session, _speech, _notices = self._build(_cli_args(backend="auto"))
        self.assertEqual(session.provider.name, "mock")
        self.assertFalse(getattr(session, "allow_mock", False))

    def test_explicit_mock_cli_sets_allow_mock(self):
        with isolated_env(self.path):
            session, _speech, _notices = self._build(_cli_args(backend="mock"))
        self.assertEqual(session.provider.name, "mock")
        self.assertTrue(getattr(session, "allow_mock", False))


if __name__ == "__main__":
    unittest.main()
