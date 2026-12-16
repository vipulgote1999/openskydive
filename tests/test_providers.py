import unittest
from unittest.mock import patch

from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.providers import (
    DexterProvider, FallbackProvider, MockProvider, OpenAICompatibleProvider,
    ProviderError,
    gestures_to_actions, resolve_provider,
)

FRAME = SyntheticFrameSource(320, 200).grab(0)


class TestMockProvider(unittest.TestCase):
    def test_open_circle_type_instruction(self):
        # Step-wise: the session re-asks with history after each action.
        p, hist, kinds = MockProvider(), [], []
        for _ in range(6):
            acts = p.plan("open editor, circle the save button and type hello", FRAME, hist)
            if not acts:
                break
            kinds.append(acts[0].kind)
            hist.append(acts[0].describe())
        self.assertEqual(kinds, ["open_app", "annotate", "type"])

    def test_style_instruction(self):
        acts = MockProvider().plan(
            "make the background red, text color white and the text bigger",
            FRAME, [])
        self.assertEqual(acts[0].kind, "overlay_style")
        self.assertEqual(acts[0].args,
                         {"bg": "red", "fg": "white", "font_size": 18})

    def test_type_with_dotted_path(self):
        acts = MockProvider().plan(
            "type echo portal-session > "
            "/data/data/com.termux/files/usr/tmp/tmp123/proof.txt",
            FRAME, [])
        self.assertEqual(acts[0].kind, "type")
        self.assertTrue(acts[0].args["text"].startswith(
            "echo portal-session > "
            "/data/data/com.termux/files/usr/tmp/tmp123/proof.txt"))
        self.assertTrue(acts[0].args["text"].endswith("\n"))

    def test_risky_instructions(self):
        self.assertEqual(MockProvider().plan("delete the file notes.txt", FRAME, [])[0].kind,
                         "delete_file")
        a = MockProvider().plan("send message: ship it", FRAME, [])
        self.assertEqual(a[0].kind, "send_message")

    def test_click_coordinates(self):
        p = MockProvider()
        first = p.plan("click at 42,77", FRAME, [])
        second = p.plan("click at 42,77", FRAME, [first[0].describe()])
        self.assertEqual(first[0].kind, "move")
        self.assertEqual(second[0].args, {"x": 42, "y": 77})


class TestOpenAICompatibleProvider(unittest.TestCase):
    def test_plan_includes_bounded_history_turns(self):
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        history = [f"step{i}" for i in range(15)]
        provider.plan("click at 5,6", FRAME, history)
        messages = captured[0]["messages"]
        self.assertEqual([m["role"] for m in messages],
                         ["system"] + ["assistant"] * 10 + ["user"])
        self.assertEqual(messages[1]["content"], "step5")
        self.assertEqual(messages[-2]["content"], "step14")
        self.assertEqual(messages[-1]["content"][0],
                         {"type": "text", "text": "click at 5,6"})
    def test_fake_transport_parses_actions(self):
        seen = {}

        def transport(payload):
            seen["payload"] = payload
            return {"choices": [{"message": {"content":
                    '{"actions":[{"kind":"click","x":10,"y":20}]}'}}]}

        p = OpenAICompatibleProvider("test-key", transport=transport)
        acts = p.plan("click it", FRAME, [])
        self.assertEqual(acts[0].kind, "click")
        self.assertEqual(seen["payload"]["messages"][1]["content"][1]["type"], "image_url")

    def test_plan_stream_sends_frame_sequence_with_timestamps(self):
        # F1 (model-facing half): plan_stream must send every recent
        # frame, in order, with per-frame timing context so the model
        # sees motion/passage of time — not just the newest PNG.
        import openskydive.frames as frames_mod
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content":
                    '{"actions":[{"kind":"click","x":3,"y":4}]}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        src = SyntheticFrameSource(320, 200)
        seq = [src.grab(i) for i in range(3)]
        acts = provider.plan_stream("click the moving box", seq, [])
        self.assertEqual(acts[0].kind, "click")
        content = captured[0]["messages"][-1]["content"]
        images = [c for c in content if c["type"] == "image_url"]
        self.assertEqual(len(images), 3)
        text_blob = " ".join(c.get("text", "") for c in content
                             if c["type"] == "text")
        self.assertIn("frame seq=2", text_blob)   # newest labelled last
        self.assertIn("timestamp", text_blob.lower())

    def test_plan_stream_empty_frames_is_clear_error(self):
        provider = OpenAICompatibleProvider("k", transport=lambda p: {})
        with self.assertRaises(ProviderError):
            provider.plan_stream("click", [], [])

    def test_http_sends_session_and_user_agent_headers(self):
        # Live-endpoint requirements discovered 2026-12-16: Go/Zen
        # endpoints 403 Python-urllib UA (Cloudflare 1010) and 400
        # without x-opencode-session routing header.
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            captured.setdefault("headers", []).append(
                {k.lower(): v for k, v in req.header_items()})
            return FakeResp()

        provider = OpenAICompatibleProvider("k")
        with patch("openskydive.providers.urllib.request.urlopen",
                   side_effect=fake_urlopen):
            provider._http({})
            provider._http({})
        h1, h2 = captured["headers"]
        self.assertTrue(h1.get("x-opencode-session"))
        self.assertEqual(h1["x-opencode-session"],
                         h2["x-opencode-session"])  # stable per provider
        self.assertIn("Mozilla", h1.get("user-agent", ""))

    def test_provider_timeout_from_env(self):
        import os
        saved = (os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT"),
                 os.environ.get("OPENAI_API_KEY"))
        os.environ["OPENSKYDIVE_PROVIDER_TIMEOUT"] = "7.5"
        os.environ["OPENAI_API_KEY"] = "test-key"
        try:
            p = OpenAICompatibleProvider.from_env()
            self.assertEqual(p.timeout, 7.5)
            os.environ["OPENSKYDIVE_PROVIDER_TIMEOUT"] = "bogus"
            with self.assertRaises(ProviderError):
                OpenAICompatibleProvider.from_env()
        finally:
            for key, val in zip(("OPENSKYDIVE_PROVIDER_TIMEOUT",
                                 "OPENAI_API_KEY"), saved):
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val

    def test_missing_key_is_clear_error(self):
        import os
        saved = os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaises(ProviderError):
                OpenAICompatibleProvider.from_env()
        finally:
            if saved is not None:
                os.environ["OPENAI_API_KEY"] = saved


class TestRealHttpProvider(unittest.TestCase):
    def test_openai_compatible_over_real_localhost_http(self):
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                seen["auth"] = self.headers.get("Authorization")
                seen["path"] = self.path
                body = _json.dumps({"choices": [{"message": {"content":
                    '{"actions":[{"kind":"click","x":3,"y":4}]}'}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            p = OpenAICompatibleProvider(
                "test-key", base_url=f"http://127.0.0.1:{port}/v1")
            acts = p.plan("click", FRAME, [])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(acts[0].kind, "click")
        self.assertEqual(seen["auth"], "Bearer test-key")
        self.assertEqual(seen["path"], "/v1/chat/completions")


class TestRealtimeAudioProvider(unittest.TestCase):
    def test_plan_text_path_maps_function_calls(self):
        sent = []

        def transport(events):
            sent.extend(events)
            return [{"type": "response.output_item.added",
                     "item": {"type": "function_call", "name": "click",
                              "arguments": '{"kind":"click","x":7,"y":8}'}}]

        from openskydive.providers import RealtimeAudioProvider
        acts = RealtimeAudioProvider(transport=transport).plan(
            "click at 7,8", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 7, "y": 8})])
        self.assertEqual(sent[0]["type"], "conversation.item.create")

    def test_timeout_from_env(self):
        import os
        from openskydive.providers import RealtimeAudioProvider
        with patch.dict(os.environ, {"OPENSKYDIVE_PROVIDER_TIMEOUT": "7.5"}):
            self.assertEqual(
                RealtimeAudioProvider(transport=lambda e: []).timeout, 7.5)
        with patch.dict(os.environ, {"OPENSKYDIVE_PROVIDER_TIMEOUT": "bogus"}):
            self.assertEqual(
                RealtimeAudioProvider(transport=lambda e: []).timeout, 30.0)

    def test_history_item_sent_when_present(self):
        from openskydive.providers import RealtimeAudioProvider
        sent = []

        def transport(events):
            sent.extend(events)
            return []

        provider = RealtimeAudioProvider(transport=transport)
        provider.plan_from_audio([b"\x01"], FRAME,
                                 ["click x=1 y=2", "type text='hi'"])
        hist = [e for e in sent
                if e.get("type") == "conversation.item.create"]
        self.assertEqual(len(hist), 1)
        self.assertIn("click x=1 y=2",
                      hist[0]["item"]["content"][0]["text"])
        sent.clear()
        provider.plan("open editor", FRAME, ["open_app name='editor'"])
        hist = [e for e in sent if "Previous actions" in str(e)]
        self.assertEqual(len(hist), 1)
        sent.clear()
        provider.plan("open editor", FRAME, [])
        self.assertEqual([e for e in sent if "Previous actions" in str(e)],
                         [])

    def test_plan_from_audio_sends_chunks_and_skips_bad_args(self):
        sent = []

        def transport(events):
            sent.extend(events)
            return [{"type": "response.function_call_arguments.done",
                     "arguments": "not-json"},
                    {"type": "response.output_item.added",
                     "item": {"type": "function_call",
                              "arguments": '{"kind":"type","text":"hi"}'}}]

        from openskydive.providers import RealtimeAudioProvider
        acts = RealtimeAudioProvider(transport=transport).plan_from_audio(
            [b"\x01\x02"], FRAME, [])
        self.assertEqual([a.kind for a in acts], ["type"])
        appends = [e for e in sent
                   if e["type"] == "input_audio_buffer.append"]
        self.assertEqual(appends[0]["audio"], "AQI=")
        self.assertTrue(any(e["type"] == "input_audio_buffer.commit"
                            for e in sent))


class TestDexterCmdTimeout(unittest.TestCase):
    def test_cmd_transport_honours_provider_timeout(self):
        import os
        import sys
        import tempfile
        import time
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "sleep_bridge.py")
            with open(script, "w") as fh:
                fh.write("import json,sys,time\n"
                         "time.sleep(3)\n"
                         "print(json.dumps({'gestures': []}))\n")
            env = {"OPENSKYDIVE_DEXTER_CMD": f"{sys.executable} {script}",
                   "OPENSKYDIVE_PROVIDER_TIMEOUT": "1"}
            with patch.dict(os.environ, env):
                from openskydive.providers import DexterProvider
                provider = DexterProvider()
                t0 = time.monotonic()
                with self.assertRaises(ProviderError):
                    provider.plan("click at 1,2", FRAME, [])
                self.assertLess(time.monotonic() - t0, 2.5)


class TestDexterProvider(unittest.TestCase):
    def test_gesture_mapping(self):
        acts = gestures_to_actions([
            {"gesture": "move", "x": 100, "y": 50},
            {"gesture": "click", "x": 100, "y": 50},
            {"gesture": "scroll_down"},
            {"gesture": "bogus", "x": 1, "y": 1},
        ])
        # move immediately before a click at identical coords is coalesced
        # away (the executor positions the pointer for the click itself)
        self.assertEqual([a.kind for a in acts], ["click", "scroll"])
        self.assertEqual(acts[0].args, {"x": 100, "y": 50})
        self.assertEqual(acts[1].args["direction"], "down")

    def test_fake_transport_and_impossible_status(self):
        p = DexterProvider(transport=lambda i, png: {
            "status": "impossible", "gestures": [{"gesture": "click", "x": 5, "y": 6}]})
        acts = p.plan("do the thing", FRAME, [])
        self.assertEqual(acts[0].kind, "click")
        self.assertEqual(acts[-1].kind, "overlay_text")

    def test_command_transport_via_env(self):
        import os
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "dexter_bridge.py")
            with open(script, "w") as fh:
                fh.write("import sys,json; json.load(sys.stdin); "
                         "print(json.dumps({'gestures':[{'gesture':'click','x':7,'y':8}]}))\n")
            saved = os.environ.get("OPENSKYDIVE_DEXTER_CMD")
            os.environ["OPENSKYDIVE_DEXTER_CMD"] = f"{sys.executable} {script}"
            try:
                acts = DexterProvider().plan("click", FRAME, [])
            finally:
                if saved is None:
                    os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
                else:
                    os.environ["OPENSKYDIVE_DEXTER_CMD"] = saved
        self.assertEqual(acts[0].kind, "click")
        self.assertEqual(acts[0].args, {"x": 7, "y": 8})

    def test_no_websockets_is_clear_error(self):
        p = DexterProvider()  # default transport; websockets usually absent in CI
        try:
            import websockets  # noqa: F401
            self.skipTest("websockets installed; server absence tested elsewhere")
        except ImportError:
            with self.assertRaises(ProviderError):
                p.plan("click", FRAME, [])


class TestFallbackProvider(unittest.TestCase):
    def test_first_success_after_failure(self):
        class Boom:
            name = "boom"

            def plan(self, instruction, frame, history):
                raise ProviderError("boom")

        acts = FallbackProvider([Boom(), MockProvider()]).plan(
            "click at 5,6", FRAME, [])
        self.assertEqual(acts[0].kind, "move")

    def test_all_fail_collects_errors(self):
        class Boom:
            name = "boom"

            def plan(self, instruction, frame, history):
                raise ProviderError("boom")

        p = FallbackProvider([Boom(), Boom()])
        with self.assertRaises(ProviderError):
            p.plan("click", FRAME, [])
        self.assertEqual(len(p.errors), 2)

    def test_resolve_fallback_without_keys_is_mock_only(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in
                 ("OPENAI_API_KEY", "OPENSKYDIVE_DEXTER_WS_URL",
                  "OPENSKYDIVE_DEXTER_CMD")}
        try:
            prov, _ = resolve_provider("fallback")
            self.assertEqual(prov.name, "fallback")
            self.assertEqual([p.name for p in prov.providers], ["mock"])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


class TestResolve(unittest.TestCase):
    def test_resolve_dexter_unreachable_raises(self):
        import os
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with patch.dict(os.environ,
                        {"OPENSKYDIVE_DEXTER_WS_URL": f"ws://127.0.0.1:{port}/ws"}):
            os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
            with self.assertRaises(ProviderError):
                resolve_provider("dexter")

    def test_resolve_dexter_reachable_ok(self):
        import os
        import socket
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            with patch.dict(os.environ,
                            {"OPENSKYDIVE_DEXTER_WS_URL": f"ws://127.0.0.1:{port}/ws"}):
                os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
                prov, _note = resolve_provider("dexter")
                self.assertEqual(prov.name, "dexter")
        finally:
            listener.close()

    def test_auto_is_mock_without_keys(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "OPENSKYDIVE_DEXTER_WS_URL")}
        try:
            prov, _ = resolve_provider("auto")
            self.assertEqual(prov.name, "mock")
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_action_validation(self):
        with self.assertRaises(ValueError):
            Action("explode")
        with self.assertRaises(TypeError):
            Action("click", {"x": 1.5, "y": 2})


if __name__ == "__main__":
    unittest.main()
