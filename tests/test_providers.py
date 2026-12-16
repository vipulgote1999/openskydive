import unittest
from unittest.mock import patch

from openskydive.actions import Action
from openskydive.frames import Frame, SyntheticFrameSource
from openskydive.providers import (
    DexterProvider, FallbackProvider, MockProvider, OpenAICompatibleProvider,
    ProviderError,
    gestures_to_actions, resolve_provider,
)

FRAME = SyntheticFrameSource(320, 200).grab(0)


def _dexter_deps():
    try:
        import msgpack
        from PIL import Image
    except ImportError:
        raise unittest.SkipTest(
            "dexter client deps (msgpack/Pillow) not installed")
    return msgpack, Image


class _FakeDexterWS:
    """Scripted vla_protocol server connection for provider tests.

    Each fake connection has its own message history (so concurrent
    sockets can be checked independently); optional hooks let tests hold
    or abandon a call mid-session."""

    def __init__(self, msgpack, *, shared_sent=None, end_reply_type="session_ended",
                 before_action=None, before_action_raises=None,
                 config_reply_type="server_config", on_close=None):
        self.msgpack = msgpack
        self.shared_sent = shared_sent
        self.end_reply_type = end_reply_type
        self.config_reply_type = config_reply_type
        self.before_action = before_action
        self.before_action_raises = before_action_raises
        self.on_close = on_close
        self.sent = []
        self.last = None
        self.session_id = None
        self.sessions = 0
        self.closed = False
        self.close_calls = 0

    def send(self, data):
        if self.closed:
            raise RuntimeError("websocket closed")
        msg = self.msgpack.unpackb(data)
        self.last = msg
        self.sent.append(msg)
        if self.shared_sent is not None:
            self.shared_sent.append(msg)

    def recv(self, timeout=None):
        if self.closed:
            raise RuntimeError("websocket closed")
        last = self.last or {}
        kind = last.get("type")
        if kind == "config":
            if self.config_reply_type == "server_config":
                reply = {"type": "server_config", "protocol_version": 106,
                         "model": "dexter-1-0.8b"}
            else:
                reply = {"type": self.config_reply_type}
        elif kind == "view":
            reply = {"type": "view_set",
                     "capture": {"x": 0, "y": 0,
                                 "w": last["display"]["w"],
                                 "h": last["display"]["h"]}}
        elif kind == "warmup":
            reply = {"type": "warmup_done"}
        elif kind == "session_begin":
            self.sessions += 1
            self.session_id = last["session_id"]
            reply = {"type": "session_ready", "session_id": self.session_id}
        elif kind == "obs":
            if last.get("request"):
                if self.before_action is not None:
                    self.before_action(self)
                if self.before_action_raises is not None:
                    raise self.before_action_raises
                reply = {"type": "actions", "session_id": self.session_id,
                         "rows": [[0.5, 0.5, 1, 0, 0],
                                  [0.5, 0.5, 0, 0, 0]],
                         "step_status": "none"}
            else:
                reply = {"type": "obs_ack", "session_id": self.session_id,
                         "frame_id": last.get("frame_id")}
        elif kind == "session_end":
            reply = {"type": self.end_reply_type,
                     "session_id": self.session_id}
        elif kind in ("instruction", "session_end_ack"):
            raise AssertionError(f"unexpected recv after {kind}")
        else:
            raise AssertionError(f"unexpected recv after {kind}")
        return self.msgpack.packb(reply)

    def close(self):
        self.close_calls += 1
        if self.closed:
            return
        self.closed = True
        if self.on_close is not None:
            self.on_close()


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

    def test_plan_stream_reuses_cached_encoded_frames(self):
        # Overlapping recent frames across steps must not be downscaled and
        # PNG-encoded again on every plan call.
        import openskydive.providers as prov
        calls = {"n": 0}
        orig = prov._downscaled_png

        def counted(frame, max_width):
            calls["n"] += 1
            return orig(frame, max_width)

        def transport(payload):
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        src = SyntheticFrameSource(320, 200)
        frames = [src.grab(i) for i in range(4)]
        with patch.object(prov, "_downscaled_png", side_effect=counted):
            provider.plan_stream("click it", frames[:3], [])
            provider.plan_stream("click it", frames[:3], [])
            provider.plan_stream("click it", frames[1:4], [])
        self.assertEqual(calls["n"], 4)

    def test_plan_stream_empty_frames_is_clear_error(self):
        provider = OpenAICompatibleProvider("k", transport=lambda p: {})
        with self.assertRaises(ProviderError):
            provider.plan_stream("click", [], [])

    def test_plan_downscales_wide_frames_and_rescales_coords(self):
        # Latency tuning (live 1920px frames were seconds-scale):
        # provider downscales to image_max_width and scales returned
        # coordinates back to the original frame space.
        import struct as _struct

        def transport(payload):
            captured["payload"] = payload
            msg = payload["messages"][-1]["content"]
            img = [c for c in msg if c["type"] == "image_url"][0]
            captured["url"] = img["image_url"]["url"]
            return {"choices": [{"message": {"content":
                    '{"actions":[{"kind":"click","x":21,"y":38}]}'}}]}

        captured = {}
        wide = SyntheticFrameSource(320, 200).grab(0)
        provider = OpenAICompatibleProvider("k", transport=transport,
                                            image_max_width=160)
        acts = provider.plan("click at 42,77", wide, [])
        import base64 as _b64
        png = _b64.b64decode(captured["url"].split(",", 1)[1])
        dw, dh = _struct.unpack(">II", png[16:24])
        self.assertEqual((dw, dh), (160, 100))
        self.assertEqual(acts[0].args["x"], 42)   # 21 * (320/160)
        self.assertEqual(acts[0].args["y"], 76)
        # Payload must state sent-image vs original dimensions so the
        # model answers in sent-image pixels (live deepseek doubled
        # coordinates when told "original space" while seeing 960px).
        sent_text = " ".join(c.get("text", "") for c in
                             captured["payload"]["messages"][-1]["content"]
                             if c["type"] == "text")
        self.assertIn("160x100", sent_text)
        self.assertIn("320x200", sent_text)
        # Literal coordinate instructions mention ORIGINAL screen pixels:
        # the model must divide by the downscale factor (live: "click at
        # 960,540" was treated as shown-image 960,540 -> doubled 1920,1080).
        self.assertIn("divide by", sent_text.lower())
        self.assertIn("original screen pixels", sent_text.lower())

    def test_system_prompt_has_grounding_guidance(self):
        from openskydive.providers import _SYSTEM
        low = _SYSTEM.lower()
        self.assertIn("newest frame", low)
        self.assertIn("not visible", low)

    def test_prompts_teach_dialog_mnemonic_confirm(self):
        # Dialog-confirm grounding (Calc save flow): Enter alone did
        # not confirm the native save dialog; prompts must teach the
        # button-mnemonic keyboard fallback (Alt+S for Save).
        from openskydive.providers import _PLAN_SYSTEM, _SYSTEM
        for prompt in (_SYSTEM, _PLAN_SYSTEM):
            low = prompt.lower()
            self.assertIn("mnemonic", low)
            self.assertIn("alt+s", low)

    def test_malformed_action_entries_are_skipped_not_fatal(self):
        # Live deepseek at stream_frames=1 returned {"wait": 2}
        # (no "kind") — one malformed entry must not kill the whole
        # plan; valid entries still execute.
        def transport(payload):
            return {"choices": [{"message": {"content":
                    '{"actions":[{"wait": 2}, {"kind":"click","x":1,"y":2}, "junk"]}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        acts = provider.plan("click at 1,2", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])

    def test_plan_task_retries_once_on_empty_actions(self):
        # Live GUI bug: plan_task occasionally returned {"actions": []}
        # for a valid instruction, so the GUI showed "Done (0 executed)"
        # and nothing happened. One corrective retry must recover.
        replies = [
            '{"actions": []}',
            '{"actions": [{"kind": "open_app", "app": "Google Chrome"},'
            ' {"kind": "wait", "seconds": 2}]}',
        ]
        calls = []

        def transport(payload):
            calls.append(payload)
            content = replies[min(len(calls) - 1, len(replies) - 1)]
            return {"choices": [{"message": {"content": content}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        acts = provider.plan_task("open the Google Chrome browser", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["open_app", "wait"])
        self.assertEqual(len(calls), 2)
        # The corrective user nudge is in the retry payload.
        retry_texts = [c.get("text", "") for c in
                       calls[1]["messages"][-1]["content"]]
        self.assertTrue(any("no actions" in t for t in retry_texts))

    def test_plan_task_accepts_true_empty_after_retry(self):
        calls = []

        def transport(payload):
            calls.append(payload)
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        self.assertEqual(provider.plan_task("already done", FRAME, []), [])
        self.assertEqual(len(calls), 2)

    def test_plan_prompt_teaches_termination_and_lists_done_actions(self):
        # Live-loop fix (deepseek repeated clicks until deadline):
        # the system prompt must say when to return empty actions,
        # and the payload must list already-executed actions.
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        provider.plan("click at 42,77", FRAME, ["click x=42 y=77"])
        messages = captured[0]["messages"]
        system = messages[0]["content"].lower()
        self.assertIn("already", system)
        self.assertIn("empty", system)
        user_text = " ".join(c.get("text", "") for c in messages[-1]["content"]
                             if c["type"] == "text")
        self.assertIn("click x=42 y=77", user_text)

    def test_done_context_excludes_conversation_turns(self):
        # History mixes conversation renderings ("user: ...") with
        # executed actions; only executed actions count as done —
        # otherwise the model finishes before doing anything (live bug).
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        provider.plan("click at 42,77", FRAME, ["user: click at 42,77"])
        user_text = " ".join(c.get("text", "")
                             for c in captured[0]["messages"][-1]["content"]
                             if c["type"] == "text")
        self.assertNotIn("Already executed", user_text)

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


class TestHybridProvider(unittest.TestCase):
    def _providers(self, dexter_actions, llm_actions, dexter_raises=False):
        from openskydive.providers import HybridProvider

        class Fake:
            def __init__(self, actions, raises=False):
                self.actions = actions
                self.raises = raises
                self.calls = []

            def plan(self, instruction, frame, history):
                self.calls.append(instruction)
                if self.raises:
                    raise RuntimeError("dexter down")
                return list(self.actions)

            def plan_stream(self, instruction, frames, history):
                self.calls.append(instruction)
                if self.raises:
                    raise RuntimeError("dexter down")
                return list(self.actions)

        dex = Fake(dexter_actions, raises=dexter_raises)
        llm = Fake(llm_actions)
        return HybridProvider(dex, llm), dex, llm

    def test_click_instruction_routes_to_dexter(self):
        h, dex, llm = self._providers(
            [Action("click", {"x": 1, "y": 2})], [Action("type", {"text": "x"})])
        acts = h.plan("Click the center of the screen", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])
        self.assertEqual(llm.calls, [])

    def test_type_instruction_routes_to_llm(self):
        h, dex, llm = self._providers(
            [Action("move", {"x": 1, "y": 2})], [Action("type", {"text": "hi"})])
        acts = h.plan("type hello world", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["type"])
        self.assertEqual(dex.calls, [])

    def test_dexter_empty_first_step_falls_back_to_llm(self):
        h, dex, llm = self._providers([], [Action("click", {"x": 3, "y": 4})])
        acts = h.plan("Click the Apply button", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])
        self.assertEqual(len(llm.calls), 1)

    def test_dexter_failure_falls_back_to_llm(self):
        h, dex, llm = self._providers([], [Action("click", {"x": 3, "y": 4})],
                                      dexter_raises=True)
        acts = h.plan("Click the Apply button", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])

    def test_dexter_done_not_overridden_after_progress(self):
        # Once actions executed (history non-empty), dexter's empty
        # (done) is respected — no llm second-guessing mid-task.
        h, dex, llm = self._providers([], [Action("click", {"x": 3, "y": 4})])
        acts = h.plan("Click the Apply button", FRAME, ["click x=1 y=2"])
        self.assertEqual(acts, [])
        self.assertEqual(llm.calls, [])


class TestHybridCoordinateRouting(unittest.TestCase):
    def test_literal_coordinate_instruction_routes_to_llm(self):
        # Dexter ignores literal coordinates; coordinate instructions
        # must go to the chat planner instead.
        from openskydive.providers import HybridProvider

        class Dex:
            name = "dexter"

            def plan(self, instruction, frame, history):
                raise AssertionError("Dexter must not handle literal coords")

        class Llm:
            name = "llm"

            def plan(self, instruction, frame, history):
                return [Action("click", {"x": 100, "y": 100})]

        acts = HybridProvider(Dex(), Llm()).plan("click at 100,100", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 100, "y": 100})])


class TestPlannedHybridProvider(unittest.TestCase):
    def _setup(self):
        from openskydive.providers import PlannedHybridProvider

        class FakeLLM:
            name = "llm"

            def __init__(self):
                self.plan_task_calls = 0

            def plan(self, instruction, frame, history):
                raise AssertionError("planned hybrid must use plan_task, not plan")

            def plan_task(self, instruction, frame, history):
                self.plan_task_calls += 1
                return [Action("open_app", {"app": "editor"}),
                        Action("click", {"x": 1, "y": 2, "target": "Save button"}),
                        Action("type", {"text": "hello\n"})]

        class FakeDexter:
            name = "dexter"
            execute_chunk = True

            def __init__(self):
                self.instructions = []

            def plan(self, instruction, frame, history):
                self.instructions.append(instruction)
                return [Action("move", {"x": 5, "y": 5}),
                        Action("click", {"x": 5, "y": 5})]

            def plan_stream(self, instruction, frames, history):
                return self.plan(instruction, frames[-1], history)

        llm, dex = FakeLLM(), FakeDexter()
        return PlannedHybridProvider(dex, llm), llm, dex

    def test_llm_plans_once_dexter_grounds_pointer_steps(self):
        h, llm, dex = self._setup()
        instr = "open editor and click Save and type hello"
        a1 = h.plan(instr, FRAME, [])
        self.assertEqual([a.kind for a in a1], ["open_app"])
        a2 = h.plan(instr, FRAME, ["open_app app='editor'"])
        self.assertEqual([a.kind for a in a2], ["move"])  # dexter grounding
        a3 = h.plan(instr, FRAME, ["open_app app='editor'", "move x=5 y=5"])
        self.assertEqual([a.kind for a in a3], ["click"])  # dexter pending
        a4 = h.plan(instr, FRAME, ["open_app app='editor'", "click x=5 y=5"])
        self.assertEqual([a.kind for a in a4], ["type"])   # planned passthrough
        a5 = h.plan(instr, FRAME, ["type text='hello\\n'"])
        self.assertEqual(a5, [])  # done
        self.assertEqual(llm.plan_task_calls, 1)  # planned ONCE
        self.assertEqual(len(dex.instructions), 1)  # grounded once
        self.assertIn("Save", dex.instructions[0])

    def test_dexter_failure_falls_back_to_planned_coords(self):
        from openskydive.providers import PlannedHybridProvider

        class BadDexter:
            name = "dexter"

            def plan(self, instruction, frame, history):
                raise RuntimeError("dexter down")

        class FakeLLM:
            name = "llm"

            def plan_task(self, instruction, frame, history):
                return [Action("click", {"x": 42, "y": 77})]

        h = PlannedHybridProvider(BadDexter(), FakeLLM())
        acts = h.plan("click the thing", FRAME, [])
        self.assertEqual([(a.kind, a.args["x"]) for a in acts],
                         [("click", 42)])

    def test_explicit_coordinate_instruction_skips_dexter_grounding(self):
        # Literal coords "click at 100,100": planned coords (after the
        # sent-image rescale) are authoritative; Dexter ignores
        # literal coordinates and would ground semantically elsewhere.
        from openskydive.providers import PlannedHybridProvider

        class RecordingDexter:
            name = "dexter"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                raise AssertionError("Dexter must not override literal coords")

            def plan_stream(self, instruction, frames, history):
                return self.plan(instruction, frames[-1], history)

        class FakeLLM:
            name = "llm"

            def plan_task(self, instruction, frame, history):
                return [Action("click", {"x": 100, "y": 100})]

        dex = RecordingDexter()
        h = PlannedHybridProvider(dex, FakeLLM())
        acts = h.plan("click at 100,100", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("click", {"x": 100, "y": 100})])
        self.assertEqual(dex.calls, 0)

    def test_move_only_grounding_clicks_at_grounded_position(self):
        # Live bug: Dexter returned only 'move' for a planned click;
        # the planned click was dropped and the session stopped with
        # nothing clicked. Live flow also showed the grounded move
        # (175,528, on the button) is more accurate than the LLM's
        # planned coords (220,440); turn the grounded move into the
        # planned press at that position.
        from openskydive.providers import PlannedHybridProvider

        class MoveOnlyDexter:
            name = "dexter"

            def plan(self, instruction, frame, history):
                return [Action("move", {"x": 100, "y": 200})]

            def plan_stream(self, instruction, frames, history):
                return self.plan(instruction, frames[-1], history)

        class FakeLLM:
            name = "llm"

            def plan_task(self, instruction, frame, history):
                return [Action("click", {"x": 42, "y": 77}),
                        Action("wait", {"seconds": 1})]

        h = PlannedHybridProvider(MoveOnlyDexter(), FakeLLM())
        instr = "click the Apply button"
        self.assertEqual([(a.kind, a.args) for a in h.plan(instr, FRAME, [])],
                         [("click", {"x": 100, "y": 200})])
        self.assertEqual([(a.kind, a.args) for a in h.plan(instr, FRAME, [])],
                         [("wait", {"seconds": 1})])
        self.assertEqual(h.plan(instr, FRAME, []), [])

    def test_plan_task_prompt_asks_full_list(self):
        captured = []

        def transport(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content": '{"actions": []}'}}]}

        provider = OpenAICompatibleProvider("k", transport=transport)
        provider.plan_task("open editor and type hello", FRAME, [])
        system = captured[0]["messages"][0]["content"].lower()
        self.assertIn("complete ordered list", system)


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

    def _ws_env(self):
        return {
            "OPENAI_API_KEY": "sk-live-abcdefghijklmnop1234",
            "OPENSKYDIVE_REALTIME_URL": (
                "ws://alice:supersecretpw@127.0.0.1:1/ws"
                "?token=tok-abcdef123456"),
        }

    def test_ws_transport_connect_failure_is_redacted_provider_error(self):
        import os
        from openskydive.providers import RealtimeAudioProvider
        try:
            import websockets.sync.client  # noqa: F401
        except ImportError:
            self.skipTest("websockets not installed")
        url = self._ws_env()["OPENSKYDIVE_REALTIME_URL"]
        with patch.dict(os.environ, self._ws_env()):
            with patch(
                "websockets.sync.client.connect",
                side_effect=OSError(
                    f"connect failed to {url}\n"
                    "Authorization: Bearer sk-othersecret123456\r\n"
                    "api_key=abcdef123456"),
            ):
                with self.assertRaises(ProviderError) as cm:
                    RealtimeAudioProvider().plan("click", FRAME, [])
        text = str(cm.exception)
        self.assertIn("realtime-audio server unreachable", text)
        self.assertIn("[redacted]", text)
        for leaked in ("supersecretpw", "tok-abcdef123456",
                       "sk-live-abcdefghijklmnop1234",
                       "sk-othersecret123456", "abcdef123456"):
            self.assertNotIn(leaked, text)
        self.assertNotIn("\n", text)
        self.assertNotIn("\r", text)

    def test_ws_transport_recv_decode_and_send_failures_classified(self):
        import os
        from openskydive.providers import RealtimeAudioProvider
        try:
            import websockets.sync.client  # noqa: F401
        except ImportError:
            self.skipTest("websockets not installed")

        class FakeWS:
            def __init__(self, *, recv_error=None, recv_data=None,
                         send_error=None):
                self.recv_error = recv_error
                self.recv_data = recv_data
                self.send_error = send_error

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send(self, data):
                if self.send_error is not None:
                    raise self.send_error

            def recv(self, timeout=None):
                if self.recv_error is not None:
                    raise self.recv_error
                return self.recv_data

        cases = [
            FakeWS(recv_error=TimeoutError(
                "timed out\nAuthorization: Bearer sk-leakleak123456")),
            FakeWS(recv_data="not-json\n{sk-leakleak123456}"),
            FakeWS(send_error=RuntimeError(
                "send failed\r\napi_key=leakkey123456")),
        ]
        with patch.dict(os.environ, self._ws_env()):
            for fake in cases:
                with patch("websockets.sync.client.connect",
                           return_value=fake):
                    with self.assertRaises(ProviderError) as cm:
                        RealtimeAudioProvider().plan("click", FRAME, [])
                text = str(cm.exception)
                self.assertIn("realtime-audio server unreachable", text)
                self.assertNotIn("\n", text)
                self.assertNotIn("\r", text)
                for leaked in ("supersecretpw", "tok-abcdef123456",
                               "sk-leakleak123456", "leakkey123456"):
                    self.assertNotIn(leaked, text)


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

    def test_set_pointer_norm_clamps_for_observation_state(self):
        p = DexterProvider(transport=lambda i, png: {"gestures": []})
        p.set_pointer_norm(0.25, 1.7)
        self.assertEqual(p._cursor_norm, (0.25, 1.0))
        p.set_pointer_norm(-3, 0.4)
        self.assertEqual(p._cursor_norm, (0.0, 0.4))

    def test_no_websockets_is_clear_error(self):
        p = DexterProvider()  # default transport; websockets usually absent in CI
        try:
            import websockets  # noqa: F401
            self.skipTest("websockets installed; server absence tested elsewhere")
        except ImportError:
            with self.assertRaises(ProviderError):
                p.plan("click", FRAME, [])


class TestDexterRowsToActions(unittest.TestCase):
    """Real Dexter-1 server rows ([x_norm, y_norm, left, right, scroll])
    -> OpenSkydive Actions. Buttons > 0.5 = down, |scroll| >= 0.5
    (upstream PlayNumbers thresholds); positive scroll = up."""

    def _acts(self, rows, capture=(0, 0, 1000, 500), frame=(1000, 500)):
        from openskydive.providers import dexter_rows_to_actions
        return dexter_rows_to_actions(rows, capture, frame[0], frame[1])

    def test_click_on_press_onset(self):
        rows = [[0.5, 0.5, 0, 0, 0], [0.5, 0.5, 1, 0, 0],
                [0.5, 0.5, 0, 0, 0], [0.5, 0.5, 0, 0, 0]]
        acts = self._acts(rows)
        self.assertEqual([a.kind for a in acts], ["click"])
        self.assertEqual(acts[0].args, {"x": 500, "y": 250})

    def test_double_click_two_onsets_same_place(self):
        rows = [[0.2, 0.4, 1, 0, 0], [0.2, 0.4, 0, 0, 0],
                [0.21, 0.4, 1, 0, 0], [0.21, 0.4, 0, 0, 0]]
        acts = self._acts(rows)
        self.assertEqual([a.kind for a in acts], ["double_click"])
        self.assertEqual(acts[0].args, {"x": 200, "y": 200})

    def test_right_click_onset(self):
        rows = [[0.1, 0.2, 0, 1, 0], [0.1, 0.2, 0, 0, 0]]
        acts = self._acts(rows)
        self.assertEqual([a.kind for a in acts], ["right_click"])
        self.assertEqual(acts[0].args, {"x": 100, "y": 100})

    def test_scroll_direction(self):
        up = self._acts([[0.5, 0.5, 0, 0, 1.0]])
        self.assertEqual(up[0].kind, "scroll")
        self.assertEqual(up[0].args["direction"], "up")
        self.assertGreaterEqual(up[0].args["amount"], 1)
        down = self._acts([[0.5, 0.5, 0, 0, -1.0]])
        self.assertEqual(down[0].args["direction"], "down")

    def test_move_only_chunk_uses_last_row(self):
        rows = [[0.1, 0.1, 0, 0, 0], [0.3, 0.2, 0, 0, 0], [0.4, 0.6, 0, 0, 0]]
        acts = self._acts(rows)
        self.assertEqual([a.kind for a in acts], ["move"])
        self.assertEqual(acts[0].args, {"x": 400, "y": 300})

    def test_capture_offset_and_frame_clamping(self):
        # capture rect sits inside the frame; out-of-range norms clamp
        # to the frame edge instead of escaping it.
        acts = self._acts([[0.5, 0.5, 1, 0, 0]], capture=(100, 50, 800, 400))
        self.assertEqual(acts[0].args, {"x": 500, "y": 250})
        acts = self._acts([[2.0, 2.0, 1, 0, 0]], capture=(100, 50, 800, 400))
        self.assertEqual(acts[0].args, {"x": 999, "y": 499})


class TestDexterProbeVerdict(unittest.TestCase):
    def test_close_code_classification(self):
        from openskydive.providers import dexter_probe_verdict
        self.assertEqual(dexter_probe_verdict(4400), "dexter")
        self.assertEqual(dexter_probe_verdict(1008), "busy")
        self.assertEqual(dexter_probe_verdict(4401), "key-refused")
        self.assertEqual(dexter_probe_verdict(1006), "not-dexter")
        self.assertEqual(dexter_probe_verdict(None), "not-dexter")


class TestDexterVlaSession(unittest.TestCase):
    def test_plan_speaks_vla_protocol_and_maps_rows(self):
        try:
            import msgpack  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("dexter client deps (msgpack/Pillow) not installed")
        import msgpack
        from openskydive.providers import DexterProvider

        sent: list[dict] = []

        class FakeWS:
            """Scripted Dexter-1 server speaking vla_protocol over a
            duck-typed websockets-sync connection (send/recv/close)."""

            def __init__(self):
                self.session_id = None
                self.obs_seen = 0

            def send(self, data):
                sent.append(msgpack.unpackb(data))

            def recv(self, timeout=None):
                last = sent[-1]
                kind = last["type"]
                if kind == "config":
                    reply = {"type": "server_config", "protocol_version": 106,
                             "control_hz": 30,
                             "image_schedule": {"request_stride": 4,
                                                "images_per_request": 1,
                                                "image_stride": 1,
                                                "image_on_every_capture": True},
                             "play": {"button_threshold": 0.5,
                                      "cursor_deadzone": 0.0,
                                      "scroll_threshold": 0.5,
                                      "scroll_gain": 1.0},
                             "combine": {"name": "play_steps", "numbers": {}},
                             "model": "dexter-1-0.8b"}
                elif kind == "view":
                    reply = {"type": "view_set",
                             "capture": {"x": 0, "y": 0, "w": 320, "h": 200}}
                elif kind == "warmup":
                    reply = {"type": "warmup_done"}
                elif kind == "session_begin":
                    self.session_id = last["session_id"]
                    reply = {"type": "session_ready",
                             "session_id": self.session_id}
                elif kind == "obs":
                    self.obs_seen = last["frame_id"]
                    if last["frame_id"] >= 11:
                        reply = {"type": "actions",
                                 "session_id": self.session_id,
                                 "rows": [[0.5, 0.5, 1, 0, 0],
                                          [0.5, 0.5, 0, 0, 0]],
                                 "first_frame_id": last["frame_id"] + 2,
                                 "read_frame_id": last["frame_id"],
                                 "inference_ms": 12.0,
                                 "step_status": "none"}
                    else:
                        reply = {"type": "obs_ack",
                                 "session_id": self.session_id,
                                 "frame_id": last["frame_id"]}
                elif kind == "session_end":
                    reply = {"type": "session_ended",
                             "session_id": last["session_id"]}
                else:  # instruction: no direct reply expected
                    raise AssertionError(f"unexpected recv after {kind}")
                return msgpack.packb(reply)

            def close(self):
                pass

        fake = FakeWS()
        provider = DexterProvider(url="ws://127.0.0.1:8765/ws",
                                  ws_connect=lambda *a, **k: fake)
        acts = provider.plan("click the box", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])
        self.assertEqual(acts[0].args, {"x": 160, "y": 100})
        self.assertEqual([m["type"] for m in sent[:5]],
                         ["config", "view", "warmup", "session_begin",
                          "instruction"])
        obs = [m for m in sent if m["type"] == "obs"]
        self.assertTrue(obs)
        self.assertTrue(obs[0]["frame"].startswith(b"\xff\xd8"))  # JPEG
        self.assertEqual(obs[0]["text"] if "text" in obs[0] else "ok", "ok")
        self.assertEqual(provider.server_model, "dexter-1-0.8b")

    def test_plan_stream_requests_action_on_newest_obs_only(self):
        try:
            import msgpack  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("dexter client deps (msgpack/Pillow) not installed")
        import msgpack
        from openskydive.frames import SyntheticFrameSource
        from openskydive.providers import DexterProvider

        sent: list[dict] = []

        class FakeWS:
            session_id = None

            def send(self, data):
                sent.append(msgpack.unpackb(data))

            def recv(self, timeout=None):
                last = sent[-1]
                kind = last["type"]
                if kind == "config":
                    reply = {"type": "server_config", "protocol_version": 106,
                             "control_hz": 30, "model": "dexter-1-0.8b"}
                elif kind == "view":
                    reply = {"type": "view_set",
                             "capture": {"x": 0, "y": 0, "w": 320, "h": 200}}
                elif kind == "warmup":
                    reply = {"type": "warmup_done"}
                elif kind == "session_begin":
                    self.session_id = last["session_id"]
                    reply = {"type": "session_ready",
                             "session_id": self.session_id}
                elif kind == "obs":
                    if last["request"]:
                        # Real server starts a model call as soon as an obs
                        # requests one. Requesting on an earlier obs grounds
                        # the action against that stale frame.
                        reply = {"type": "actions",
                                 "session_id": self.session_id,
                                 "rows": [[0.5, 0.5, 1, 0, 0]],
                                 "step_status": "none"}
                    else:
                        reply = {"type": "obs_ack",
                                 "session_id": self.session_id,
                                 "frame_id": last["frame_id"]}
                elif kind == "session_end":
                    reply = {"type": "session_ended",
                             "session_id": last["session_id"]}
                else:
                    raise AssertionError(f"unexpected recv after {kind}")
                return msgpack.packb(reply)

            def close(self):
                pass

        src = SyntheticFrameSource(320, 200)
        frames = [src.grab(i) for i in range(3)]
        provider = DexterProvider(url="ws://127.0.0.1:8765/ws",
                                  ws_connect=lambda *a, **k: FakeWS())
        acts = provider.plan_stream("click the box", frames, [])
        obs = [m for m in sent if m["type"] == "obs"]
        self.assertEqual(len(obs), 12)
        self.assertEqual([m["request"] for m in obs], [False] * 11 + [True])
        self.assertEqual([m["frame_id"] for m in obs], list(range(12)))
        self.assertEqual([a.kind for a in acts], ["click"])
        self.assertEqual(acts[0].args, {"x": 160, "y": 100})


class TestDexterVlaReuse(unittest.TestCase):
    def _deps(self):
        try:
            import msgpack  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("dexter client deps (msgpack/Pillow) not installed")
        return msgpack

    def _fake_server(self, msgpack, sent, *, fail_second_session=False):
        class FakeWS:
            def __init__(self):
                self.session_id = None
                self.sessions = 0
                self.fail_second = fail_second_session

            def send(self, data):
                msg = msgpack.unpackb(data)
                if (msg.get("type") == "session_begin"
                        and self.sessions >= 1 and self.fail_second):
                    raise RuntimeError("stale connection")
                sent.append(msg)

            def recv(self, timeout=None):
                last = sent[-1]
                kind = last["type"]
                if kind == "config":
                    reply = {"type": "server_config", "protocol_version": 106,
                             "model": "dexter-1-0.8b"}
                elif kind == "view":
                    w = last["display"]["w"]
                    h = last["display"]["h"]
                    reply = {"type": "view_set",
                             "capture": {"x": 0, "y": 0, "w": w, "h": h}}
                elif kind == "warmup":
                    reply = {"type": "warmup_done"}
                elif kind == "session_begin":
                    self.sessions += 1
                    self.session_id = last["session_id"]
                    reply = {"type": "session_ready",
                             "session_id": self.session_id}
                elif kind == "obs":
                    if last["request"]:
                        reply = {"type": "actions",
                                 "session_id": self.session_id,
                                 "rows": [[0.5, 0.5, 1, 0, 0]],
                                 "step_status": "none"}
                    else:
                        reply = {"type": "obs_ack",
                                 "session_id": self.session_id,
                                 "frame_id": last["frame_id"]}
                elif kind == "session_end":
                    reply = {"type": "session_ended",
                             "session_id": self.session_id}
                else:
                    raise AssertionError(f"unexpected recv after {kind}")
                return msgpack.packb(reply)

            def close(self):
                sent.append({"type": "client_closed"})

        return FakeWS

    def test_reuses_ws_config_view_warmup_and_jpeg_cache(self):
        msgpack = self._deps()
        from openskydive.providers import DexterProvider
        sent = []
        FakeWS = self._fake_server(msgpack, sent)
        connects = {"n": 0}

        def connect(*a, **k):
            connects["n"] += 1
            return FakeWS()

        provider = DexterProvider(url="ws://127.0.0.1:1/ws", ws_connect=connect)
        try:
            src = SyntheticFrameSource(320, 200)
            frames = [src.grab(i) for i in range(3)]
            a1 = provider.plan_stream("click the box", frames[:1], [])
            a2 = provider.plan_stream("click the box", frames, [])
            self.assertEqual([a.kind for a in a1], ["click"])
            self.assertEqual([a.kind for a in a2], ["click"])
            self.assertEqual(connects["n"], 1)
            types = [m["type"] for m in sent]
            self.assertEqual(types.count("config"), 1)
            self.assertEqual(types.count("view"), 1)
            self.assertEqual(types.count("warmup"), 1)
            self.assertEqual(types.count("session_begin"), 2)
            self.assertEqual(types.count("session_end"), 2)
            obs = [m for m in sent if m["type"] == "obs"]
            self.assertEqual(len(obs), 24)
            # First session replays frame 0; second session's frame 0 is a
            # cache hit (identical JPEG bytes) and its newest obs is frame 2.
            self.assertEqual(obs[0]["frame"], obs[12]["frame"])
            self.assertNotEqual(obs[-1]["frame"], obs[12]["frame"])
        finally:
            provider.close()

    def test_reconnects_fresh_when_reused_connection_is_stale(self):
        msgpack = self._deps()
        from openskydive.providers import DexterProvider
        sent = []
        Flaky = self._fake_server(msgpack, sent, fail_second_session=True)
        connects = {"n": 0}
        servers = []

        def connect(*a, **k):
            connects["n"] += 1
            ws = Flaky() if connects["n"] == 1 else self._fake_server(
                msgpack, sent)()
            servers.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws", ws_connect=connect)
        try:
            acts1 = provider.plan("click the box", FRAME, [])
            acts2 = provider.plan("click the box", FRAME, [])
            self.assertEqual([a.kind for a in acts1], ["click"])
            self.assertEqual([a.kind for a in acts2], ["click"])
            self.assertEqual(connects["n"], 2)
            types = [m["type"] for m in sent]
            self.assertEqual(types.count("session_begin"), 2)  # 1st + retry
            self.assertEqual(types.count("config"), 2)
            self.assertIn("client_closed", types)
        finally:
            provider.close()

    def test_reconnects_when_frame_size_changes(self):
        msgpack = self._deps()
        from openskydive.providers import DexterProvider
        from openskydive.frames import Frame
        sent = []
        connects = {"n": 0}

        def connect(*a, **k):
            connects["n"] += 1
            return self._fake_server(msgpack, sent)()

        provider = DexterProvider(url="ws://127.0.0.1:1/ws", ws_connect=connect)
        try:
            src = SyntheticFrameSource(320, 200)
            f1 = src.grab(0)
            f2 = Frame(seq=1, timestamp=1.0, width=160, height=100,
                       source="synthetic", pixels=b"\x00" * (160 * 100 * 3))
            provider.plan("click the box", f1, [])
            provider.plan("click the box", f2, [])
            self.assertEqual(connects["n"], 2)
            views = [m for m in sent if m["type"] == "view"]
            self.assertEqual([v["display"]["w"] for v in views], [320, 160])
        finally:
            provider.close()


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
                  "OPENSKYDIVE_DEXTER_CMD", "OPENSKYDIVE_D1_URL")}
        try:
            prov, _ = resolve_provider("fallback")
            self.assertEqual(prov.name, "fallback")
            self.assertEqual([p.name for p in prov.providers], ["mock"])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_resolve_fallback_includes_d1_when_url_set(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in
                 ("OPENAI_API_KEY", "OPENSKYDIVE_DEXTER_WS_URL",
                  "OPENSKYDIVE_DEXTER_CMD")}
        os.environ["OPENSKYDIVE_D1_URL"] = "http://127.0.0.1:18080/v1/systemone"
        try:
            prov, _ = resolve_provider("fallback")
            names = [p.name for p in prov.providers]
            self.assertEqual(names, ["d1-omni", "mock"])
        finally:
            os.environ.pop("OPENSKYDIVE_D1_URL", None)
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


class TestDexterLifecycleWiring(unittest.TestCase):
    def test_custom_dexter_port_is_not_service_managed(self):
        # Custom test/external websocket URLs must not trigger systemd
        # start/stop of the local Dexter service.
        from openskydive.providers import _dexter_lifecycle_for

        self.assertIsNone(_dexter_lifecycle_for("ws://127.0.0.1:8766/ws"))
        self.assertIsNone(_dexter_lifecycle_for("ws://127.0.0.1:9/ws"))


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
        with patch.dict(os.environ,
                        {"OPENSKYDIVE_DEXTER_WS_URL": "ws://127.0.0.1:8766/ws"}):
            os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
            with patch("openskydive.providers._probe_dexter_ws",
                       return_value="dexter-1-0.8b") as probe:
                prov, note = resolve_provider("dexter")
                self.assertEqual(prov.name, "dexter")
                self.assertIn("model=dexter-1-0.8b", note)
                probe.assert_called_once_with("ws://127.0.0.1:8766/ws")

    def test_resolve_dexter_plain_tcp_listener_is_not_dexter(self):
        # Regression: the old TCP-only probe accepted ANY process holding
        # the port (e.g. an unrelated app on 8765). A raw socket listener
        # must not pass as a Dexter-1 server.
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
                with self.assertRaises(ProviderError):
                    resolve_provider("dexter")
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


class TestDexterConcurrencyAndCleanup(unittest.TestCase):
    def test_concurrent_plans_lease_distinct_sockets(self):
        import threading
        msgpack, _ = _dexter_deps()
        connections = []
        lock = threading.Lock()
        overlap = threading.Barrier(2, timeout=5)

        def connect(*a, **k):
            ws = _FakeDexterWS(
                msgpack, before_action=lambda _ws: overlap.wait())
            with lock:
                connections.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        results, errors = [], []

        def run():
            try:
                results.append(provider.plan("click the box", FRAME, []))
            except BaseException as exc:  # noqa: BLE001 - test collection
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            self.assertEqual(len(connections), 2)
            self.assertEqual(len({id(ws) for ws in connections}), 2)
            for ws in connections:
                kinds = [m["type"] for m in ws.sent]
                self.assertEqual(kinds.count("config"), 1)
                self.assertEqual(kinds.count("session_begin"), 1)
                self.assertEqual(kinds.count("session_end"), 1)
                self.assertEqual(ws.sessions, 1)
            for result in results:
                self.assertEqual([a.kind for a in result], ["click"])
        finally:
            provider.close()
        self.assertTrue(all(ws.closed for ws in connections))
        self.assertIsNone(provider._idle_conn)
        self.assertEqual(provider._active_conns, set())

    def test_abandoned_call_closes_only_its_socket_other_stays_idle(self):
        import threading
        msgpack, _ = _dexter_deps()

        class Abandon(BaseException):
            pass

        ws1 = _FakeDexterWS(msgpack)
        ws2 = _FakeDexterWS(msgpack)
        connects = []

        def connect(*a, **k):
            ws = ws1 if not connects else ws2
            connects.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        try:
            # First call succeeds and leaves ws1 idle.
            provider.plan("click the box", FRAME, [])
            self.assertIs(provider._idle_conn.ws, ws1)

            entered = threading.Event()
            release = threading.Event()
            calls = {"n": 0}
            hook_lock = threading.Lock()

            def abandon_on_second_session(ws):
                with hook_lock:
                    calls["n"] += 1
                    n = calls["n"]
                if n >= 1:
                    entered.set()
                    release.wait(5)
                    raise Abandon()

            ws1.before_action = abandon_on_second_session
            errors = []

            def abandoned_call():
                try:
                    provider.plan("click the box", FRAME, [])
                except BaseException as exc:  # noqa: BLE001 - intentional
                    errors.append(exc)

            t = threading.Thread(target=abandoned_call)
            t.start()
            self.assertTrue(entered.wait(5))
            # While call A is active on ws1, a second call must open its own
            # fresh socket (ws2) and leave it idle on success.
            acts = provider.plan("click the box", FRAME, [])
            self.assertEqual([a.kind for a in acts], ["click"])
            self.assertEqual(len(connects), 2)
            self.assertIs(provider._idle_conn.ws, ws2)
            release.set()
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], Abandon)
            # Only the abandoned call's local socket was closed.
            self.assertTrue(ws1.closed)
            self.assertFalse(ws2.closed)
            self.assertIs(provider._idle_conn.ws, ws2)
            # Next sequential call reuses ws2 (no third connection).
            provider.plan("click the box", FRAME, [])
            self.assertEqual(len(connects), 2)
        finally:
            provider.close()
        self.assertTrue(ws1.closed)
        self.assertTrue(ws2.closed)

    def test_non_provider_exception_cleans_up_socket(self):
        msgpack, _ = _dexter_deps()

        class Abandon(BaseException):
            pass

        ws = _FakeDexterWS(msgpack, before_action_raises=Abandon())
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        try:
            with self.assertRaises(Abandon):
                provider.plan("click the box", FRAME, [])
            self.assertTrue(ws.closed)
            self.assertIsNone(provider._idle_conn)
        finally:
            provider.close()

    def test_close_closes_active_and_idle_sockets(self):
        import threading
        msgpack, _ = _dexter_deps()
        ws1 = _FakeDexterWS(msgpack)
        ws2 = _FakeDexterWS(msgpack)
        connects = []

        def connect(*a, **k):
            ws = ws1 if not connects else ws2
            connects.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        # Seed an idle connection (ws1).
        provider.plan("click the box", FRAME, [])
        entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}
        hook_lock = threading.Lock()

        def block_second_call(ws):
            with hook_lock:
                calls["n"] += 1
                n = calls["n"]
            if n >= 1:
                entered.set()
                release.wait(5)
                if ws.closed:
                    raise RuntimeError("closed while active")

        ws1.before_action = block_second_call
        ws1.on_close = release.set
        result_holder = []

        def active_call():
            try:
                provider.plan("click the box", FRAME, [])
            except BaseException as exc:  # noqa: BLE001 - close races
                result_holder.append(exc)

        t = threading.Thread(target=active_call)
        t.start()
        self.assertTrue(entered.wait(5))
        # ws1 is active; a second call opens ws2 fresh and leaves it idle.
        provider.plan("click the box", FRAME, [])
        self.assertIsNotNone(provider._idle_conn)
        self.assertIs(provider._idle_conn.ws, ws2)
        self.assertEqual(len(connects), 2)
        # close() must close both the active ws1 and idle ws2.
        provider.close()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertTrue(ws1.closed)
        self.assertTrue(ws2.closed)
        self.assertIsNone(provider._idle_conn)
        self.assertEqual(provider._active_conns, set())
        with self.assertRaises(ProviderError):
            provider.plan("click the box", FRAME, [])
        provider.close()  # idempotent

    def test_session_end_invalid_reply_fails_and_frees_socket(self):
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack, end_reply_type="unexpected")
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        try:
            with self.assertRaises(ProviderError):
                provider.plan("click the box", FRAME, [])
            self.assertTrue(ws.closed)
            self.assertIsNone(provider._idle_conn)
        finally:
            provider.close()

    def test_session_end_failure_on_reused_socket_reconnects_fresh(self):
        msgpack, _ = _dexter_deps()
        connects = []

        def connect(*a, **k):
            ws = _FakeDexterWS(msgpack)
            connects.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        try:
            provider.plan("click the box", FRAME, [])
            self.assertEqual(len(connects), 1)
            ws_old = connects[0]
            # Make the currently-idle socket fail session_end on reuse.
            # (It already succeeded once; first call's reply was valid, so
            # flip it for the next session.)
            ws_old.end_reply_type = "unexpected"
            acts = provider.plan("click the box", FRAME, [])
            self.assertEqual([a.kind for a in acts], ["click"])
            self.assertEqual(len(connects), 2)
            self.assertTrue(ws_old.closed)
            self.assertIs(provider._idle_conn.ws, connects[1])
        finally:
            provider.close()


class TestDexterAuditFixes(unittest.TestCase):
    def test_encoded_only_w0_frame_plans_on_vla(self):
        msgpack, _ = _dexter_deps()
        from openskydive.frames import Frame, encode_png
        png = encode_png(20, 10, b"\x00" * (20 * 10 * 3))
        frame = Frame(seq=0, timestamp=0.0, width=0, height=0,
                      source="tool", encoded=png)
        ws = _FakeDexterWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        try:
            acts = provider.plan("click the box", frame, [])
            self.assertEqual([a.kind for a in acts], ["click"])
            self.assertEqual(acts[0].args, {"x": 10, "y": 5})
        finally:
            provider.close()

    def test_vla_plan_and_stream_skip_full_frame_png_encode(self):
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        try:
            with patch("openskydive.providers.frame_png",
                       side_effect=AssertionError(
                           "VLA path must not encode full-frame PNG")):
                acts1 = provider.plan("click the box", FRAME, [])
                frames = [SyntheticFrameSource(320, 200).grab(i)
                          for i in range(2)]
                acts2 = provider.plan_stream("click the box", frames, [])
            self.assertEqual([a.kind for a in acts1], ["click"])
            self.assertEqual([a.kind for a in acts2], ["click"])
            self.assertIsNone(provider._prev_png)
            self.assertIsNone(provider._stream_frames)
        finally:
            provider.close()

    def test_threaded_streams_do_not_consume_each_others_frames(self):
        import threading
        msgpack, _ = _dexter_deps()
        from openskydive.frames import Frame

        def mkframe(seq):
            return Frame(seq=seq, timestamp=float(seq), width=4, height=4,
                         source="t", pixels=bytes([seq % 256, 1, 2]) * 16)

        stream_a = [mkframe(10), mkframe(11), mkframe(12)]
        stream_b = [mkframe(20), mkframe(21)]
        connections = []
        lock = threading.Lock()
        action_barrier = threading.Barrier(2, timeout=10)

        def connect(*a, **k):
            ws = _FakeDexterWS(
                msgpack, before_action=lambda _ws: action_barrier.wait())
            with lock:
                connections.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        barrier = threading.Barrier(2, timeout=10)
        orig_ensure = DexterProvider._ensure_open

        def synced_ensure(self):
            orig_ensure(self)
            barrier.wait()

        def fake_jpeg(self, frame, Image, view_state, image=None):
            return f"jpeg-{frame.seq}".encode(), view_state["mapping"]

        results = {}
        errors = []

        def run(name, stream):
            try:
                results[name] = provider.plan_stream(
                    "click the box", stream, [])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        try:
            with patch.object(DexterProvider, "_ensure_open", synced_ensure), \
                    patch.object(DexterProvider, "_frame_jpeg", fake_jpeg):
                threads = [
                    threading.Thread(target=run, args=("a", stream_a)),
                    threading.Thread(target=run, args=("b", stream_b)),
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), ["a", "b"])
            self.assertEqual(len(connections), 2)
            seen_streams = set()
            for ws in connections:
                obs = [m for m in ws.sent if m.get("type") == "obs"]
                self.assertEqual(len(obs), 12)
                seen_streams.add(frozenset(m["frame"] for m in obs))
            self.assertEqual(seen_streams, {
                frozenset({b"jpeg-10", b"jpeg-11", b"jpeg-12"}),
                frozenset({b"jpeg-20", b"jpeg-21"}),
            })
            self.assertIsNone(provider._stream_frames)
            self.assertIsNone(provider._prev_png)
        finally:
            provider.close()

    def test_plan_stream_does_not_retain_frame_references(self):
        import gc
        import weakref
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        transport_provider = DexterProvider(
            transport=lambda instruction, png: {"gestures": []})

        def refs_for(prov):
            src = SyntheticFrameSource(320, 200)
            frames = [src.grab(0), src.grab(1)]
            refs = [weakref.ref(f) for f in frames]
            prov.plan_stream("click the box", frames, [])
            return refs

        try:
            for prov in (provider, transport_provider):
                refs = refs_for(prov)
                gc.collect()
                self.assertTrue(all(r() is None for r in refs))
                self.assertIsNone(prov._stream_frames)
            self.assertIsNone(transport_provider._prev_png)
        finally:
            provider.close()

    def test_command_bridge_prev_frame_semantics_sequential(self):
        import os
        from openskydive.frames import frame_png as fpng
        with patch.dict(os.environ, {"OPENSKYDIVE_DEXTER_CMD": "true"}):
            provider = DexterProvider()
        calls = []

        def fake_command(instruction, png, prev_png):
            calls.append((instruction, png, prev_png))
            return {"gestures": []}

        provider._command_transport = fake_command
        src = SyntheticFrameSource(320, 200)
        f1, f2, f3, f4 = [src.grab(i) for i in range(4)]
        try:
            provider.plan("one", f1, [])
            self.assertEqual(calls[-1][2], None)
            self.assertEqual(provider._prev_png, fpng(f1))
            provider.plan("two", f2, [])
            self.assertEqual(calls[-1][1], fpng(f2))
            self.assertEqual(calls[-1][2], fpng(f1))
            provider.plan_stream("three", [f3, f4], [])
            self.assertEqual(calls[-1][1], fpng(f4))
            self.assertEqual(calls[-1][2], fpng(f3))
            self.assertEqual(provider._prev_png, fpng(f4))
            # Single-frame stream falls back to the explicit stored prev.
            provider.plan_stream("four", [f3], [])
            self.assertEqual(calls[-1][1], fpng(f3))
            self.assertEqual(calls[-1][2], fpng(f4))
            self.assertEqual(provider._prev_png, fpng(f3))
            self.assertIsNone(provider._stream_frames)
        finally:
            provider.close()

    def test_close_during_plan_stream_does_not_repopulate(self):
        msgpack, _ = _dexter_deps()

        class RowsWS(_FakeDexterWS):
            def recv(self, timeout=None):
                data = super().recv(timeout)
                msg = self.msgpack.unpackb(data)
                if msg.get("type") == "actions":
                    msg["rows"] = [[0.8, 0.9, 1, 0, 0],
                                   [0.8, 0.9, 0, 0, 0]]
                    msg["step_status"] = "complete"
                    return self.msgpack.packb(msg)
                return data

        box = {}
        closed_in_call = []

        def before_action(ws):
            box["provider"].close()
            closed_in_call.append(True)

        ws = RowsWS(msgpack, before_action=before_action)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        box["provider"] = provider
        src = SyntheticFrameSource(320, 200)
        frames = [src.grab(i) for i in range(2)]
        with self.assertRaises(ProviderError):
            provider.plan_stream("click the box", frames, [])
        self.assertEqual(closed_in_call, [True])
        self.assertTrue(ws.closed)
        self.assertEqual(len(provider._jpeg_cache), 0)
        self.assertIsNone(provider._prev_png)
        self.assertIsNone(provider._stream_frames)
        self.assertIsNone(provider._idle_conn)
        self.assertEqual(provider._active_conns, set())
        self.assertEqual(provider._cursor_norm, (0.5, 0.5))
        self.assertIsNone(provider._done_instruction)
        with self.assertRaises(ProviderError):
            provider.plan_stream("click the box", frames, [])

    def test_close_during_command_transport_does_not_write_prev(self):
        import os
        with patch.dict(os.environ, {"OPENSKYDIVE_DEXTER_CMD": "true"}):
            provider = DexterProvider()
        seen = []

        def fake_command(instruction, png, prev_png):
            seen.append(prev_png)
            provider.close()
            return {"gestures": [{"gesture": "click", "x": 1, "y": 2}]}

        provider._command_transport = fake_command
        with self.assertRaises(ProviderError):
            provider.plan("click", FRAME, [])
        self.assertEqual(seen, [None])
        self.assertIsNone(provider._prev_png)
        self.assertIsNone(provider._stream_frames)
        self.assertEqual(provider._done_instruction, None)
        with self.assertRaises(ProviderError):
            provider.plan("click", FRAME, [])

    def test_session_end_wrong_session_id_rejected(self):
        msgpack, _ = _dexter_deps()

        class WrongSessionWS(_FakeDexterWS):
            def recv(self, timeout=None):
                data = super().recv(timeout)
                msg = self.msgpack.unpackb(data)
                if msg.get("type") == "session_ended":
                    msg["session_id"] = "osd-wrong-session"
                    return self.msgpack.packb(msg)
                return data

        ws = WrongSessionWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        try:
            with self.assertRaises(ProviderError):
                provider.plan("click the box", FRAME, [])
            self.assertTrue(ws.closed)
            self.assertIsNone(provider._idle_conn)
            self.assertEqual(provider._active_conns, set())
        finally:
            provider.close()

    def test_dexter_jpeg_cache_lru_hit_reorders_and_concurrent_access(self):
        import threading
        _, Image = _dexter_deps()
        view = {"fw": 1, "fh": 1, "stretch": False,
                "cap_rect": (0, 0, 1, 1), "mapping": (0, 0, 1, 1)}

        def tiny(byte, seq=0):
            return Frame(seq=seq, timestamp=float(seq), width=1, height=1,
                         source="t", pixels=bytes([byte % 256, 0, 0]))

        provider = DexterProvider(transport=lambda i, png: {"gestures": []})
        for i in range(16):
            provider._frame_jpeg(tiny(i, seq=i), Image, view)
        # Hit oldest entry, then add a new one: second-oldest must be evicted.
        provider._frame_jpeg(tiny(0), Image, view)
        provider._frame_jpeg(tiny(16, seq=16), Image, view)
        calls = {"n": 0}
        orig = DexterProvider._frame_image

        def counted(frame, Image_):
            calls["n"] += 1
            return orig(frame, Image_)

        with patch.object(DexterProvider, "_frame_image", side_effect=counted):
            provider._frame_jpeg(tiny(0), Image, view)
            self.assertEqual(calls["n"], 0)
            provider._frame_jpeg(tiny(1), Image, view)
            self.assertEqual(calls["n"], 1)

        concurrent = DexterProvider(
            transport=lambda i, png: {"gestures": []})
        errors = []

        def worker(base):
            try:
                for i in range(20):
                    concurrent._frame_jpeg(
                        tiny(base * 40 + i, seq=base * 40 + i),
                        Image, view)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,))
                   for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertLessEqual(len(concurrent._jpeg_cache), 16)
        for key in concurrent._jpeg_cache:
            self.assertNotIsInstance(key, Frame)
        concurrent.close()
        provider.close()


class TestProviderCaches(unittest.TestCase):
    @staticmethod
    def _tiny_frame(byte: int, seq: int = 0, timestamp: float = 0.0):
        return Frame(seq=seq, timestamp=timestamp, width=1, height=1,
                     source="test", pixels=bytes([byte, 0, 0]))

    def test_openai_image_cache_keys_by_content_not_metadata(self):
        import base64 as _b64
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        a = self._tiny_frame(0, seq=1, timestamp=1.0)
        b = self._tiny_frame(255, seq=1, timestamp=1.0)  # same metadata
        ba, fa = provider._image_b64(a)
        bb, fb = provider._image_b64(b)
        self.assertNotEqual(ba, bb)
        self.assertEqual((fa, fb), (1.0, 1.0))
        self.assertEqual(len(provider._image_cache), 2)
        # Same content with different seq/timestamp is a cache hit.
        c = self._tiny_frame(0, seq=99, timestamp=99.0)
        with patch("openskydive.providers._downscaled_png",
                   side_effect=AssertionError("content cache miss")):
            bc, fc = provider._image_b64(c)
        self.assertEqual((bc, fc), (ba, fa))
        # Cache keys/values must not retain Frame objects.
        for key, value in provider._image_cache.items():
            self.assertNotIsInstance(key, Frame)
            self.assertNotIsInstance(value, Frame)

    def test_openai_image_cache_handles_encoded_only_frames(self):
        import base64 as _b64
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        enc1 = b"\x89PNG-encoded-one"
        enc2 = b"\x89PNG-encoded-two"
        f1 = Frame(seq=0, timestamp=0.0, width=0, height=0,
                   source="tool", encoded=enc1)
        f2 = Frame(seq=0, timestamp=0.0, width=0, height=0,
                   source="tool", encoded=enc2)
        b1, fac1 = provider._image_b64(f1)
        b2, fac2 = provider._image_b64(f2)
        self.assertEqual(_b64.b64decode(b1), enc1)
        self.assertEqual(_b64.b64decode(b2), enc2)
        self.assertEqual((fac1, fac2), (1.0, 1.0))
        self.assertNotEqual(b1, b2)
        self.assertEqual(len(provider._image_cache), 2)
        f1_same_content = Frame(seq=7, timestamp=8.0, width=0, height=0,
                                source="tool", encoded=enc1)
        with patch("openskydive.providers._downscaled_png",
                   side_effect=AssertionError("encoded content cache miss")):
            b1b, _ = provider._image_b64(f1_same_content)
        self.assertEqual(b1b, b1)

    def test_openai_image_cache_bounded_eviction(self):
        import openskydive.providers as prov_mod
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        frames = [self._tiny_frame(i, seq=i, timestamp=float(i))
                  for i in range(17)]
        for f in frames:
            provider._image_b64(f)
        self.assertEqual(len(provider._image_cache), 16)
        calls = {"n": 0}
        orig = prov_mod._downscaled_png

        def counted(frame, max_width):
            calls["n"] += 1
            return orig(frame, max_width)

        with patch.object(prov_mod, "_downscaled_png", side_effect=counted):
            # Oldest entry was evicted; newest is still cached.
            provider._image_b64(frames[0])
            self.assertEqual(calls["n"], 1)
            provider._image_b64(frames[-1])
            self.assertEqual(calls["n"], 1)

    def test_openai_image_cache_thread_safe(self):
        import threading
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        errors = []

        def worker(base):
            try:
                for i in range(25):
                    provider._image_b64(
                        self._tiny_frame((base + i) % 256,
                                         seq=base * 100 + i,
                                         timestamp=float(i)))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,))
                   for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertLessEqual(len(provider._image_cache), 16)

    def test_openai_clear_caches_and_close_guard(self):
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        provider._image_b64(self._tiny_frame(1))
        self.assertEqual(len(provider._image_cache), 1)
        provider.clear_caches()
        self.assertEqual(len(provider._image_cache), 0)
        provider._image_b64(self._tiny_frame(2))
        provider.close()
        self.assertEqual(len(provider._image_cache), 0)
        with self.assertRaises(ProviderError):
            provider._image_b64(self._tiny_frame(3))
        provider.clear_caches()  # safe after close

    def test_openai_image_cache_lru_hit_reorders(self):
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        frames = [self._tiny_frame(i, seq=i, timestamp=float(i))
                  for i in range(17)]
        for f in frames[:16]:
            provider._image_b64(f)
        # Hit the oldest entry: it must become newest and survive eviction.
        provider._image_b64(frames[0])
        provider._image_b64(frames[16])
        import openskydive.providers as prov_mod
        calls = {"n": 0}
        orig = prov_mod._downscaled_png

        def counted(frame, max_width):
            calls["n"] += 1
            return orig(frame, max_width)

        with patch.object(prov_mod, "_downscaled_png", side_effect=counted):
            provider._image_b64(frames[0])
            self.assertEqual(calls["n"], 0)  # retained LRU hot entry
            provider._image_b64(frames[1])
            self.assertEqual(calls["n"], 1)  # second-oldest was evicted

    def test_openai_close_during_encode_does_not_repopulate(self):
        import openskydive.providers as prov_mod
        provider = OpenAICompatibleProvider("k",
                                            transport=lambda p: {})
        orig = prov_mod._downscaled_png
        frame = self._tiny_frame(1)

        def close_then_encode(f, max_width):
            provider.close()
            return orig(f, max_width)

        with patch.object(prov_mod, "_downscaled_png",
                          side_effect=close_then_encode):
            with self.assertRaises(ProviderError):
                provider._image_b64(frame)
        self.assertEqual(len(provider._image_cache), 0)
        with self.assertRaises(ProviderError):
            provider.plan("click", frame, [])

    def test_dexter_jpeg_cache_content_keys_view_and_eviction(self):
        msgpack, Image = _dexter_deps()
        provider = DexterProvider(transport=lambda i, png: {"gestures": []})
        view = {"fw": 2, "fh": 2, "stretch": False,
                "cap_rect": (0, 0, 2, 2), "mapping": (0, 0, 2, 2)}
        f1 = Frame(seq=0, timestamp=0.0, width=2, height=2, source="t",
                   pixels=b"\x00" * 12)
        f2 = Frame(seq=0, timestamp=0.0, width=2, height=2, source="t",
                   pixels=b"\xff" * 12)  # same metadata, different content
        j1, m1 = provider._frame_jpeg(f1, Image, view)
        j2, m2 = provider._frame_jpeg(f2, Image, view)
        self.assertNotEqual(j1, j2)
        self.assertEqual((m1, m2), (view["mapping"], view["mapping"]))
        self.assertEqual(len(provider._jpeg_cache), 2)
        # Same content + view hits without decoding again.
        f1_copy = Frame(seq=5, timestamp=5.0, width=2, height=2, source="t",
                        pixels=b"\x00" * 12)
        with patch.object(DexterProvider, "_frame_image",
                          side_effect=AssertionError("jpeg cache miss")):
            j1b, _ = provider._frame_jpeg(f1_copy, Image, view)
        self.assertEqual(j1b, j1)
        # View geometry is part of the key: same frame, new view -> new entry.
        view2 = {"fw": 2, "fh": 2, "stretch": False,
                 "cap_rect": (0, 0, 1, 1), "mapping": (0, 0, 1, 1)}
        provider._frame_jpeg(f1, Image, view2)
        self.assertEqual(len(provider._jpeg_cache), 3)
        # Bounded cache: 17 distinct frames -> at most 16 entries.
        provider2 = DexterProvider(transport=lambda i, png: {"gestures": []})
        view1 = {"fw": 1, "fh": 1, "stretch": False,
                 "cap_rect": (0, 0, 1, 1), "mapping": (0, 0, 1, 1)}
        for i in range(17):
            provider2._frame_jpeg(self._tiny_frame(i), Image, view1)
        self.assertEqual(len(provider2._jpeg_cache), 16)
        for key in provider2._jpeg_cache:
            self.assertNotIsInstance(key, Frame)

    def test_dexter_warm_plan_avoids_frame_decode(self):
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        orig = DexterProvider._frame_image
        calls = {"n": 0}

        def counted(frame, Image):
            calls["n"] += 1
            return orig(frame, Image)

        try:
            with patch.object(DexterProvider, "_frame_image",
                              side_effect=counted):
                provider.plan("click the box", FRAME, [])
                self.assertEqual(calls["n"], 1)  # warmup only
                provider.plan("click the box", FRAME, [])
                self.assertEqual(calls["n"], 1)  # warm cache hit: no decode
        finally:
            provider.close()

    def test_dexter_jpeg_cache_cleared_on_resolution_change(self):
        msgpack, _ = _dexter_deps()
        connects = []

        def connect(*a, **k):
            ws = _FakeDexterWS(msgpack)
            connects.append(ws)
            return ws

        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=connect)
        try:
            f1 = SyntheticFrameSource(320, 200).grab(0)
            f2 = Frame(seq=1, timestamp=1.0, width=160, height=100,
                       source="synthetic",
                       pixels=b"\x00" * (160 * 100 * 3))
            provider.plan("click the box", f1, [])
            old_keys = set(provider._jpeg_cache)
            self.assertTrue(old_keys)
            provider.plan("click the box", f2, [])
            self.assertEqual(len(connects), 2)
            new_keys = set(provider._jpeg_cache)
            self.assertTrue(new_keys)
            self.assertFalse(old_keys & new_keys)
        finally:
            provider.close()

    def test_dexter_clear_caches_and_close(self):
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack)
        provider = DexterProvider(url="ws://127.0.0.1:1/ws",
                                  ws_connect=lambda *a, **k: ws)
        provider.plan("click the box", FRAME, [])
        self.assertTrue(provider._jpeg_cache)
        # vla_protocol no longer encodes a full-frame previous PNG; seed
        # legacy state to verify clear_caches/close still drop everything.
        provider._prev_png = b"previous-png"
        provider._stream_frames = [FRAME]
        provider.clear_caches()
        self.assertEqual(len(provider._jpeg_cache), 0)
        self.assertIsNone(provider._prev_png)
        self.assertIsNone(provider._stream_frames)
        self.assertFalse(ws.closed)
        # Repopulate, then close: caches cleared and idle socket closed.
        provider.plan("click the box", FRAME, [])
        self.assertTrue(provider._jpeg_cache)
        provider._prev_png = b"previous-png"
        provider._stream_frames = [FRAME]
        provider.close()
        self.assertTrue(ws.closed)
        self.assertEqual(len(provider._jpeg_cache), 0)
        self.assertIsNone(provider._prev_png)
        self.assertIsNone(provider._stream_frames)
        with self.assertRaises(ProviderError):
            provider.plan("click the box", FRAME, [])

    def test_wrapper_clear_caches_and_close_propagate_recursively(self):
        from openskydive.providers import HybridProvider, PlannedHybridProvider

        class Recorder:
            name = "rec"

            def __init__(self, *, boom=False):
                self.cleared = 0
                self.closed = 0
                self.boom = boom

            def clear_caches(self):
                self.cleared += 1
                if self.boom:
                    raise RuntimeError("clear failed")

            def close(self):
                self.closed += 1
                if self.boom:
                    raise RuntimeError("close failed")

        a, b = Recorder(), Recorder(boom=True)
        FallbackProvider([a, b]).clear_caches()
        FallbackProvider([a, b]).close()
        # clear/close must reach every child even if one raises.
        self.assertEqual((a.cleared, a.closed), (1, 1))
        self.assertEqual((b.cleared, b.closed), (1, 1))

        for wrapper_cls in (HybridProvider, PlannedHybridProvider):
            rt, llm = Recorder(), Recorder()
            wrapper = wrapper_cls(rt, llm)
            wrapper.clear_caches()
            wrapper.close()
            self.assertEqual((rt.cleared, rt.closed), (1, 1))
            self.assertEqual((llm.cleared, llm.closed), (1, 1))

        rt, llm = Recorder(), Recorder()
        hybrid = HybridProvider(rt, llm)
        fallback = FallbackProvider([hybrid, MockProvider()])
        fallback.clear_caches()
        fallback.close()
        self.assertEqual((rt.cleared, rt.closed), (1, 1))
        self.assertEqual((llm.cleared, llm.closed), (1, 1))

    def test_wrapper_clear_caches_and_close_are_idempotent(self):
        from openskydive.providers import (
            D1OmniProvider, HybridProvider, PlannedHybridProvider,
            RealtimeAudioProvider,
        )

        wrappers = [
            FallbackProvider([MockProvider()]),
            HybridProvider(MockProvider(), MockProvider()),
            PlannedHybridProvider(MockProvider(), MockProvider()),
        ]
        for wrapper in wrappers:
            wrapper.clear_caches()
            wrapper.clear_caches()
            wrapper.close()
            wrapper.close()
        for provider in (
            MockProvider(), RealtimeAudioProvider(), D1OmniProvider(),
            OpenAICompatibleProvider("k", transport=lambda p: {}),
        ):
            provider.clear_caches()
            provider.clear_caches()
            provider.close()
            provider.close()

        class CountingRecorder:
            name = "rec"

            def __init__(self):
                self.cleared = self.closed = 0

            def clear_caches(self):
                self.cleared += 1

            def close(self):
                self.closed += 1

        children = [CountingRecorder(), CountingRecorder()]
        for wrapper in (
            FallbackProvider(children),
            HybridProvider(*children),
            PlannedHybridProvider(*children),
        ):
            wrapper.clear_caches()
            wrapper.clear_caches()
            wrapper.close()
            wrapper.close()
        self.assertTrue(all(c.cleared >= 1 and c.closed >= 1
                            for c in children))


class TestProviderRedaction(unittest.TestCase):
    SECRET_URL = ("ws://alice:supersecretpw@127.0.0.1:1/ws"
                  "?token=tok-abcdef123")

    def test_dexter_connect_fresh_expected_config_redacts_url(self):
        msgpack, _ = _dexter_deps()
        ws = _FakeDexterWS(msgpack, config_reply_type="bogus")
        provider = DexterProvider(url=self.SECRET_URL,
                                  ws_connect=lambda *a, **k: ws)
        try:
            with self.assertRaises(ProviderError) as cm:
                provider.plan("click the box", FRAME, [])
            text = str(cm.exception)
            self.assertNotIn("supersecretpw", text)
            self.assertNotIn("tok-abcdef123", text)
            self.assertIn("[redacted]", text)
            self.assertTrue(ws.closed)
        finally:
            provider.close()

    def test_dexter_recv_timeout_redacts_url(self):
        msgpack, _ = _dexter_deps()

        class TimeoutWS(_FakeDexterWS):
            def recv(self, timeout=None):
                if self.last and self.last.get("type") == "config":
                    raise TimeoutError("timed out")
                return super().recv(timeout)

        ws = TimeoutWS(msgpack)
        provider = DexterProvider(url=self.SECRET_URL,
                                  ws_connect=lambda *a, **k: ws)
        try:
            with self.assertRaises(ProviderError) as cm:
                provider.plan("click the box", FRAME, [])
            text = str(cm.exception)
            self.assertNotIn("supersecretpw", text)
            self.assertNotIn("tok-abcdef123", text)
            self.assertIn("[redacted]", text)
        finally:
            provider.close()

    def test_probe_dexter_redacts_url(self):
        msgpack, _ = _dexter_deps()

        class FakeConn:
            def send(self, data):
                pass

            def recv(self, timeout=None):
                raise RuntimeError("handshake failed")

            def close(self):
                pass

        class FakeClient:
            @staticmethod
            def connect(url, **kw):
                return FakeConn()

        from openskydive.providers import _probe_dexter_ws
        with patch("openskydive.providers._dexter_ws_connect",
                   return_value=FakeClient):
            with self.assertRaises(ProviderError) as cm:
                _probe_dexter_ws(self.SECRET_URL, timeout=0.1)
        text = str(cm.exception)
        self.assertNotIn("supersecretpw", text)
        self.assertNotIn("tok-abcdef123", text)
        self.assertIn("[redacted]", text)

    def test_d1_omni_unreachable_error_redacts_url(self):
        from openskydive.providers import D1OmniProvider
        provider = D1OmniProvider(
            url="http://bob:pwsecret123@127.0.0.1:1/v1/systemone",
            transport=None, timeout=0.1)
        with patch("openskydive.providers.urllib.request.urlopen",
                   side_effect=OSError("connection refused")):
            with self.assertRaises(ProviderError) as cm:
                provider.plan("click the box", FRAME, [])
        text = str(cm.exception)
        self.assertNotIn("pwsecret123", text)
        self.assertIn("[redacted]", text)

    def _assert_flat_redacted(self, text, leaked):
        self.assertNotIn("\n", text)
        self.assertNotIn("\r", text)
        self.assertIn("[redacted]", text)
        for value in leaked:
            self.assertNotIn(value, text)

    def test_openai_error_flattens_newlines_and_redacts(self):
        secret = "sk-live-abcdefghijklmnop1234"

        def transport(payload):
            raise RuntimeError(
                f"upstream rejected\nAuthorization: Bearer {secret}\r\n"
                "api_key=plainsecret123456")

        provider = OpenAICompatibleProvider("k", transport=transport)
        with self.assertRaises(ProviderError) as cm:
            provider.plan("click", FRAME, [])
        self._assert_flat_redacted(
            str(cm.exception),
            (secret, "plainsecret123456"))

    def test_d1_error_flattens_newlines_and_redacts(self):
        from openskydive.providers import D1OmniProvider
        secret = "sk-live-abcdefghijklmnop1234"
        provider = D1OmniProvider(
            url="http://bob:pwsecret123@127.0.0.1:1/v1/systemone",
            transport=None, timeout=0.1)
        with patch("openskydive.providers.urllib.request.urlopen",
                   side_effect=OSError(
                       f"refused\nAuthorization: Bearer {secret}\r\n"
                       "https://host/path?token=querysecret123456")):
            with self.assertRaises(ProviderError) as cm:
                provider.plan("click", FRAME, [])
        self._assert_flat_redacted(
            str(cm.exception),
            (secret, "pwsecret123", "querysecret123456"))

    def test_dexter_command_stderr_flattens_newlines_and_redacts(self):
        import os
        secret = "sk-live-abcdefghijklmnop1234"
        provider = DexterProvider(transport=lambda i, png: {"gestures": []})

        class Result:
            returncode = 1
            stderr = f"bridge crashed\nAuthorization: Bearer {secret}\r\n"

        with patch.dict(os.environ, {"OPENSKYDIVE_DEXTER_CMD": "true"}):
            with patch("subprocess.run", return_value=Result()):
                with self.assertRaises(ProviderError) as cm:
                    provider._command_transport("click", b"\x89PNG", None)
        self._assert_flat_redacted(str(cm.exception), (secret,))


if __name__ == "__main__":
    unittest.main()
