import types
import unittest
from unittest.mock import patch

import openskydive.input_backends as ib
from openskydive.actions import Action
from openskydive.frames import BackendUnavailable, SyntheticFrameSource
from openskydive.input_backends import (
    ActionExecutor, SyntheticInputBackend, WaylandInputBackend,
    X11InputBackend,
)
from openskydive.providers import (
    MockProvider, OpenAICompatibleProvider, _PLAN_SYSTEM, _SYSTEM,
)

FRAME = SyntheticFrameSource(320, 200).grab(0)


class TestActivateWindowAction(unittest.TestCase):
    def test_valid_action_and_from_dict(self):
        a = Action("activate_window", {"title": "Calc"})
        self.assertEqual(a.args, {"title": "Calc"})
        b = Action.from_dict({"kind": "activate_window", "title": "Terminal"},
                             source="mock")
        self.assertEqual((b.kind, b.args["title"], b.source),
                         ("activate_window", "Terminal", "mock"))
        self.assertIn("activate_window", b.describe())

    def test_title_required_nonempty_str(self):
        with self.assertRaises(ValueError):
            Action("activate_window", {"title": ""})
        with self.assertRaises(ValueError):
            Action("activate_window", {"title": "   "})
        with self.assertRaises(TypeError):
            Action("activate_window", {})
        with self.assertRaises(TypeError):
            Action("activate_window", {"title": 42})

    def test_safety_guard_passes_activate_window_as_ok(self):
        # Not in RISKY_KINDS: per-action authorized like everything, ok.
        from openskydive.safety import SafetyGuard
        action = Action("activate_window", {"title": "Calc"})
        self.assertEqual(SafetyGuard().check(action).verdict, "ok")
        SafetyGuard().authorize(action)  # must not raise


def _fake_xdotool(titles, fail_ids=(), empty_ids=()):
    """subprocess.run stand-in: search -> ids, getwindowname -> title."""
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[1] == "search":
            ids = "\n".join(str(k) for k in titles) + "\n"
            return types.SimpleNamespace(returncode=0, stdout=ids, stderr="")
        if argv[1] == "getwindowname":
            wid = argv[2]
            if wid in fail_ids:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="no such window")
            if wid in empty_ids:
                return types.SimpleNamespace(returncode=0, stdout="\n",
                                             stderr="")
            return types.SimpleNamespace(returncode=0,
                                         stdout=titles[wid] + "\n", stderr="")
        raise AssertionError(f"unexpected argv {argv}")

    return run, calls


def _x11_backend():
    # Bypass __init__ DISPLAY/xdotool checks (pattern from test_input_backends).
    return object.__new__(X11InputBackend)


class TestX11WindowListing(unittest.TestCase):
    def test_list_windows_parses_ids_and_titles_and_skips_failures(self):
        titles = {"111": "Calc — Sheet1", "222": "Terminal",
                  "333": "gone", "444": ""}
        backend = _x11_backend()
        run, calls = _fake_xdotool(titles, fail_ids={"333"},
                                   empty_ids={"444"})
        with patch.object(ib.subprocess, "run", side_effect=run):
            wins = backend.list_windows()
        self.assertEqual(wins, [{"id": "111", "title": "Calc — Sheet1"},
                                {"id": "222", "title": "Terminal"}])
        search = [c for c in calls if c[1] == "search"][0]
        self.assertEqual(search,
                         ["xdotool", "search", "--onlyvisible", "--name", ".*"])

    def test_list_windows_never_raises_on_search_failure(self):
        backend = _x11_backend()

        def boom(argv, **kw):
            raise FileNotFoundError("xdotool")

        with patch.object(ib.subprocess, "run", side_effect=boom):
            self.assertEqual(backend.list_windows(), [])

    def test_activate_window_first_case_insensitive_substring_match(self):
        titles = {"111": "Calc — Sheet1", "222": "My Calc Notes"}
        backend = _x11_backend()
        activated = []
        backend._activate_window = activated.append
        run, _ = _fake_xdotool(titles)
        with patch.object(ib.subprocess, "run", side_effect=run):
            got = backend.activate_window("calc")
        self.assertEqual(got, "111")  # first match wins
        self.assertEqual(activated, ["111"])
        self.assertEqual(backend._expected_window, "111")

    def test_activate_window_no_match_raises_backend_unavailable(self):
        backend = _x11_backend()
        backend._activate_window = lambda wid: self.fail("must not activate")
        run, _ = _fake_xdotool({"111": "Terminal"})
        with patch.object(ib.subprocess, "run", side_effect=run):
            with self.assertRaises(BackendUnavailable):
                backend.activate_window("Calc")
        with self.assertRaises(BackendUnavailable):
            backend.activate_window("")

    def test_executor_dispatches_activate_window_to_backend(self):
        backend = _x11_backend()
        backend._activate_window = lambda wid: None
        seen = []
        backend.activate_window = lambda title: seen.append(title)
        sleeps = []
        from openskydive.input_backends import _BASE_DELAY
        ex = ActionExecutor(backend, sleep=sleeps.append)
        ex.execute(Action("activate_window", {"title": "Calc"}))
        self.assertEqual(seen, ["Calc"])
        self.assertEqual(sleeps, [_BASE_DELAY["activate_window"]])


class TestSyntheticWindows(unittest.TestCase):
    def test_list_windows_defaults_empty_then_fixture(self):
        self.assertEqual(SyntheticInputBackend().list_windows(), [])
        b = SyntheticInputBackend(
            windows=[{"id": "1", "title": "Calc"}, "Terminal"])
        self.assertEqual(b.list_windows(),
                         [{"id": "1", "title": "Calc"},
                          {"id": "Terminal", "title": "Terminal"}])

    def test_activate_window_records_action(self):
        b = SyntheticInputBackend()
        ex = ActionExecutor(b, sleep=lambda s: None)
        ex.execute(Action("activate_window", {"title": "Calc"}))
        self.assertEqual([a.kind for a in b.executed], ["activate_window"])
        self.assertEqual(b.executed[0].args, {"title": "Calc"})


class TestWaylandWindows(unittest.TestCase):
    def test_list_and_activate_raise_backend_unavailable(self):
        backend = object.__new__(WaylandInputBackend)
        with self.assertRaises(BackendUnavailable):
            backend.list_windows()
        with self.assertRaises(BackendUnavailable):
            backend.activate_window("Calc")


def _capturing_provider(captured, content='{"actions": []}', **kw):
    def transport(payload):
        captured.append(payload)
        return {"choices": [{"message": {"content": content}}]}

    return OpenAICompatibleProvider("k", transport=transport, **kw)


def _user_text(payload):
    msgs = payload["messages"]
    return " ".join(c.get("text", "") for c in msgs[-1]["content"]
                    if c["type"] == "text")


class TestProviderWindowContext(unittest.TestCase):
    WINDOWS = [{"id": "1", "title": "Calc"}, {"id": "2", "title": "Terminal"}]

    def test_prompts_advertise_activate_window_schema(self):
        for prompt in (_SYSTEM, _PLAN_SYSTEM):
            self.assertIn("activate_window", prompt)
            self.assertIn("activate_window {title}", prompt)

    def test_plan_plan_task_plan_stream_include_window_list(self):
        captured = []
        p = _capturing_provider(captured)
        p.window_lister = lambda: self.WINDOWS  # post-construction wiring
        p.plan("click it", FRAME, [])
        p.plan_task("click it", FRAME, [])
        p.plan_stream("click it", [FRAME], [])
        for payload in captured:
            if "previous reply had no actions" in _user_text(payload):
                continue  # plan_task corrective retry nudge
            self.assertIn("Open windows: Calc | Terminal",
                          _user_text(payload))

    def test_unset_or_failing_lister_omits_block_and_never_raises(self):
        captured = []
        p = _capturing_provider(captured)
        p.plan("click it", FRAME, [])
        self.assertNotIn("Open windows", _user_text(captured[-1]))

        def boom():
            raise RuntimeError("no desktop")

        p.window_lister = boom
        p.plan("click it", FRAME, [])  # must not raise
        self.assertNotIn("Open windows", _user_text(captured[-1]))
        p.window_lister = lambda: []
        p.plan("click it", FRAME, [])
        self.assertNotIn("Open windows", _user_text(captured[-1]))

    def test_window_list_capped_at_300_chars(self):
        captured = []
        p = _capturing_provider(
            captured, window_lister=lambda: [{"id": str(i),
                                              "title": "T" * 50}
                                             for i in range(20)])
        p.plan("click it", FRAME, [])
        block = [c["text"] for c in captured[0]["messages"][-1]["content"]
                 if c.get("text", "").startswith("Open windows")][0]
        self.assertLessEqual(len(block), 300)

    def test_parse_activate_window_json(self):
        captured = []
        p = _capturing_provider(
            captured,
            '{"actions":[{"kind":"activate_window","title":"Calc"}]}')
        acts = p.plan("focus Calc", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("activate_window", {"title": "Calc"})])

    def test_parse_activate_window_without_title_is_skipped_not_fatal(self):
        # Tolerant parse: malformed entries skipped, valid ones kept.
        p = _capturing_provider(
            [], '{"actions":[{"kind":"activate_window"},'
                '{"kind":"click","x":1,"y":2}]}')
        acts = p.plan("go", FRAME, [])
        self.assertEqual([a.kind for a in acts], ["click"])


class TestMockFocusParsing(unittest.TestCase):
    def test_focus_instruction_yields_activate_window_first(self):
        acts = MockProvider().plan("focus Calc", FRAME, [])
        self.assertEqual([(a.kind, a.args) for a in acts],
                         [("activate_window", {"title": "Calc"})])

    def test_activate_instruction_with_the(self):
        acts = MockProvider().plan("activate the Terminal", FRAME, [])
        self.assertEqual(acts[0].kind, "activate_window")
        self.assertEqual(acts[0].args, {"title": "Terminal"})


class TestSessionWindowWiring(unittest.TestCase):
    def test_session_wires_window_lister_recursively(self):
        # Session construction assigns backend.list_windows to the
        # provider (and nested llm/realtime/providers children), so
        # planner payloads can list open windows. Backends lacking
        # the attribute must not break construction.
        from openskydive.session import AgentSession
        from openskydive.frames import SyntheticFrameSource
        from openskydive.input_backends import SyntheticInputBackend
        from openskydive.providers import FallbackProvider, MockProvider

        backend = SyntheticInputBackend(
            windows=[{"id": "1", "title": "Calc"}])
        inner = MockProvider()
        outer = FallbackProvider([inner])
        AgentSession(SyntheticFrameSource(64, 48), backend, outer)
        self.assertEqual(outer.window_lister()[0]["title"], "Calc")
        self.assertEqual(inner.window_lister()[0]["title"], "Calc")

        class Bare:
            name = "bare"

            def __getattr__(self, k):
                raise AttributeError(k)

        AgentSession(SyntheticFrameSource(64, 48), Bare(), MockProvider())


class TestActionValidation(unittest.TestCase):
    def test_type_text_bounds_controls_and_unicode(self):
        from openskydive.actions import MAX_TEXT_CHARS
        self.assertEqual(len(Action("type", {"text": "a" * MAX_TEXT_CHARS}).args["text"]),
                         MAX_TEXT_CHARS)
        with self.assertRaises(ValueError):
            Action("type", {"text": "a" * (MAX_TEXT_CHARS + 1)})
        with self.assertRaises(ValueError):
            Action("type", {"text": ""})
        with self.assertRaises(ValueError):
            Action("type", {"text": "no\x00nul"})
        with self.assertRaises(ValueError):
            Action("type", {"text": "bell\x07"})
        with self.assertRaises(ValueError):
            Action("type", {"text": "esc\x1b[2J"})
        with self.assertRaises(ValueError):
            Action("type", {"text": "zero\u200bwidth"})
        with self.assertRaises(TypeError):
            Action("type", {"text": 5})
        with self.assertRaises(ValueError):
            Action("type", {})
        # newline/tab and valid printable unicode are allowed
        a = Action("type", {"text": "héllo 😀\n\t"})
        self.assertEqual(a.args["text"], "héllo 😀\n\t")

    def test_open_app_name_bounds(self):
        from openskydive.actions import MAX_OPEN_CHARS
        self.assertEqual(
            Action("open_app", {"app": "a" * MAX_OPEN_CHARS}).args["app"],
            "a" * MAX_OPEN_CHARS)
        for bad in ("", "   ", "a" * (MAX_OPEN_CHARS + 1), "bad\x00app"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                Action("open_app", {"app": bad})
        with self.assertRaises(TypeError):
            Action("open_app", {"app": 3})
        self.assertEqual(Action("open_app", {"app": "Google Chrome"}).kind,
                         "open_app")

    def test_wait_seconds_bounds(self):
        self.assertEqual(Action("wait", {}).kind, "wait")
        for secs in (0, 0.0, 2, 10, 10.0):
            self.assertEqual(Action("wait", {"seconds": secs}).args["seconds"],
                             secs)
        for bad in (-0.1, -1, 10.1, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                Action("wait", {"seconds": bad})
        for bad in (True, "2", None):
            with self.assertRaises(TypeError, msg=repr(bad)):
                Action("wait", {"seconds": bad})

    def test_key_chords_known_and_unsupported(self):
        for keys in (["ctrl", "alt", "Delete"], ["alt", "Return"],
                     ["ctrl", "s"], ["F5"], ["F12"], ["space"], ["a"],
                     ["Control_L", "Delete"], ["ISO_Level3_Shift", "Delete"]):
            self.assertEqual(Action("key", {"keys": keys}).args["keys"], keys)
        with self.assertRaises(ValueError):
            Action("key", {"keys": []})
        with self.assertRaises(ValueError):
            Action("key", {})
        with self.assertRaises(ValueError):
            Action("key", {"keys": ["hyperkey"]})
        with self.assertRaises(ValueError):
            Action("key", {"keys": ["NoSuchKey"]})
        with self.assertRaises(ValueError):
            Action("key", {"key": "bogus"})
        with self.assertRaises(TypeError):
            Action("key", {"keys": "ctrl+s"})
        with self.assertRaises(TypeError):
            Action("key", {"keys": [123]})
        # Legacy malformed nested/dict schema still constructs (SafetyGuard
        # classifies it risky; existing safety tests rely on this).
        Action("key", {"keys": [["ctrl", "Delete"]]})
        Action("key", {"keys": {"inner": ["alt", "Delete"]}})
        Action("key", {"modifiers": ["alt"], "key": "Delete"})

    def test_key_chord_strings_split_and_single_key_dict_actions(self):
        a = Action("key", {"keys": ["ctrl+l"]})
        self.assertEqual(a.args["keys"], ["ctrl", "l"])
        b = Action("key", {"keys": ["Ctrl + Shift + T"]})
        self.assertEqual(b.args["keys"], ["Ctrl", "Shift", "T"])
        c = Action("key", {"key": "ctrl+s"})
        self.assertEqual(c.args["keys"], ["ctrl", "s"])
        d = Action.from_dict({"click": {"x": 10, "y": 20}})
        self.assertEqual((d.kind, d.args["x"], d.args["y"]), ("click", 10, 20))
        e = Action.from_dict({"wait": {"seconds": 2}})
        self.assertEqual((e.kind, e.args["seconds"]), ("wait", 2))
        w = Action.from_dict({"wait": 3})
        self.assertEqual((w.kind, w.args["seconds"]), ("wait", 3))
        t = Action.from_dict({"type": "hello"})
        self.assertEqual((t.kind, t.args["text"]), ("type", "hello"))
        u = Action.from_dict({"open_url": "https://example.com"})
        self.assertEqual(u.args["url"], "https://example.com")
        with self.assertRaises(ValueError):
            Action.from_dict({"not_a_kind": {"x": 1}})

    def test_scroll_amount_clamped_and_validated(self):
        self.assertEqual(Action("scroll", {"direction": "down", "amount": 2}).args["amount"], 2)
        self.assertEqual(Action("scroll", {"direction": "down", "amount": -5}).args["amount"], 0)
        self.assertEqual(Action("scroll", {"direction": "down", "amount": 150}).args["amount"], 100)
        self.assertEqual(Action("scroll", {"direction": "up", "amount": 3.7}).args["amount"], 3)
        self.assertEqual(Action("scroll", {"direction": "up"}).args,
                         {"direction": "up"})
        with self.assertRaises(TypeError):
            Action("scroll", {"direction": "down", "amount": "3"})
        with self.assertRaises(ValueError):
            Action("scroll", {"direction": "down", "amount": float("nan")})

    def test_coordinates_validate_x1_y1_too(self):
        with self.assertRaises(ValueError):
            Action("drag", {"x1": -1, "y1": 0, "x": 2, "y": 2})
        with self.assertRaises(TypeError):
            Action("drag", {"x1": 1.5, "y1": 0, "x": 2, "y": 2})

    def test_drag_accepts_x2_y2_and_from_aliases(self):
        a = Action("drag", {"x1": 10, "y1": 20, "x2": 30, "y2": 40})
        self.assertEqual(a.args, {"x1": 10, "y1": 20, "x": 30, "y": 40})
        b = Action("drag", {"start_x": 1, "start_y": 2,
                            "end_x": 3, "end_y": 4})
        self.assertEqual(b.args, {"x1": 1, "y1": 2, "x": 3, "y": 4})
        with self.assertRaises(ValueError):
            Action("drag", {"x1": 1, "y1": 2, "x2": -3, "y2": 4})
        with self.assertRaises(ValueError):
            Action("drag", {"x1": 1, "y1": 2})
        with self.assertRaises(ValueError):
            Action("drag", {"x2": 3, "y2": 4})
        with self.assertRaises(TypeError):
            Action("drag", {"x1": 1, "y1": 2, "x2": 3.5, "y2": 4})

    def test_from_dict_from_json_and_to_dict_compat(self):
        a = Action.from_dict({"kind": "type", "text": "hi"}, source="p")
        self.assertEqual((a.kind, a.args, a.source), ("type", {"text": "hi"}, "p"))
        b = Action.from_json('{"kind": "wait", "seconds": 2}', source="j")
        self.assertEqual((b.kind, b.args, b.source),
                         ("wait", {"seconds": 2}, "j"))
        self.assertEqual(b.to_dict(), {"kind": "wait", "seconds": 2})
        with self.assertRaises(ValueError):
            Action.from_json("{not json")
        with self.assertRaises(ValueError):
            Action.from_json('{"kind": "type", "text": "bad\\u0000"}')
        with self.assertRaises(ValueError):
            Action.from_dict({"kind": "nope"})


if __name__ == "__main__":
    unittest.main()


class TestOpenUrlActionValidation(unittest.TestCase):
    def test_open_url_kind_in_kinds_and_valid_forms(self):
        from openskydive.actions import KINDS, Action, validate_url
        self.assertIn("open_url", KINDS)
        for url in (
            "https://www.youtube.com",
            "http://example.com/path?q=1#frag",
            "https://sub.example.co.uk:8443/watch?v=abc&list=xyz",
            "http://[::1]:8080/test",
        ):
            with self.subTest(url=url):
                a = Action("open_url", {"url": url}, "p")
                self.assertEqual(a.kind, "open_url")
                self.assertEqual(a.args["url"], url)
                self.assertIn(f"url={url!r}", a.describe())
                self.assertEqual(validate_url(url), url)
                b = Action.from_dict({"kind": "open_url", "url": url})
                self.assertEqual(b.to_dict(), {"kind": "open_url", "url": url})

    def test_open_url_normalizes_surrounding_spaces_and_json(self):
        a = Action("open_url", {"url": "  https://example.com/a?b=1  "}, "p")
        self.assertEqual(a.args["url"], "https://example.com/a?b=1")
        b = Action.from_json('{"kind": "open_url", "url": "https://example.com/x"}',
                             source="json")
        self.assertEqual((b.kind, b.args["url"], b.source),
                         ("open_url", "https://example.com/x", "json"))

    def test_open_url_rejects_unsafe_or_malformed_urls(self):
        from openskydive.actions import MAX_URL_CHARS
        bad = [
            "", "   ", "https://", "https:///path", "youtube.com",
            "javascript:alert(1)", "file:///etc/passwd",
            "data:text/html,<h1>x</h1>", "ftp://example.com/file",
            "https://user:pass@example.com/", "https://user@example.com/",
            "https://exa mple.com/", "https://example.com/a b",
            "https://example.com/\n", "https://example.com/a\x00b",
            "https://-bad.com/", "https://bad..com/",
            "https://example.com:99999/", "https://example.com:0/",
            "https://example.com\\@evil.com/",
            "https://example.com/" + "a" * MAX_URL_CHARS,
        ]
        for url in bad:
            with self.subTest(url=url[:60]):
                with self.assertRaises(ValueError):
                    Action("open_url", {"url": url})
        for bad_type in (None, 3, ["https://example.com"], {}):
            with self.subTest(bad_type=bad_type):
                with self.assertRaises(TypeError):
                    Action("open_url", {"url": bad_type})

    def test_safety_guard_allows_open_url_as_non_risky(self):
        from openskydive.safety import SafetyGuard
        action = Action("open_url", {"url": "https://www.youtube.com"})
        self.assertEqual(SafetyGuard().check(action).verdict, "ok")
        SafetyGuard().authorize(action)
