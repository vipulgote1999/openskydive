import time
import unittest

from openskydive import instant
from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend, WaylandInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.providers import MockProvider
from openskydive.session import AgentSession, SessionConfig


class TestInstantMatch(unittest.TestCase):
    def test_scroll_variants(self):
        i = instant.match("scroll down")
        self.assertEqual((i.kind, i.direction, i.amount), ("scroll", "down", 3))
        i = instant.match("Please scroll UP 4 times.")
        self.assertEqual((i.direction, i.amount), ("up", 4))
        i = instant.match("scroll down a bit")
        self.assertEqual((i.direction, i.amount), ("down", 1))
        i = instant.match("scroll down a lot")
        self.assertEqual((i.direction, i.amount), ("down", 8))
        i = instant.match("scroll down a page")
        self.assertEqual((i.direction, i.amount), ("down", instant.PAGE_NOTCHES))
        i = instant.match("scroll up half a page")
        self.assertEqual((i.direction, i.amount), ("up", 4))
        i = instant.match("scroll down 2 pages")
        self.assertEqual((i.direction, i.amount), ("down", 14))
        i = instant.match("page up")
        self.assertEqual((i.direction, i.amount), ("up", instant.PAGE_NOTCHES))
        self.assertIsNone(instant.match("scroll down 0"))
        self.assertIsNone(instant.match("scroll down 31"))

    def test_again_repeats_recent_scroll_only(self):
        now = 100.0
        last = (98.0, "up", 5)
        i = instant.match("again", last_scroll=last, now=now)
        self.assertEqual((i.kind, i.direction, i.amount, i.scale),
                         ("repeat", "up", 5, 1.0))
        i = instant.match("a little more", last_scroll=last, now=now)
        self.assertEqual((i.kind, i.direction, i.amount, i.scale),
                         ("repeat", "up", 5, 0.5))
        self.assertIsNone(instant.match("again", last_scroll=last, now=120.0))
        self.assertIsNone(instant.match("again"))

    def test_shortcuts_and_key_chords(self):
        i = instant.match("next tab")
        self.assertEqual((i.kind, i.keys), ("press", ("ctrl", "Tab")))
        i = instant.match("previous tab")
        self.assertEqual(i.keys, ("ctrl", "shift", "Tab"))
        i = instant.match("zoom in")
        self.assertEqual(i.keys, ("ctrl", "="))
        i = instant.match("zoom out")
        self.assertEqual(i.keys, ("ctrl", "-"))
        i = instant.match("press ctrl+l")
        self.assertEqual(i.keys, ("ctrl", "l"))
        i = instant.match("press Enter")
        self.assertEqual(i.keys, ("Return",))
        i = instant.match("press cmd+shift+t")
        self.assertEqual(i.keys, ("super", "shift", "t"))
        self.assertIsNone(instant.match("press"))
        self.assertIsNone(instant.match("press +++"))

    def test_unknown_press_words_fall_through_to_planner(self):
        self.assertIsNone(instant.match("press the button"))
        self.assertIsNone(instant.match("press save"))
        self.assertIsNone(instant.match("press return click 10 20"))
        self.assertIsNone(instant.match("press ctrl+the button"))
        # Known key names, F-keys, single printable chars and modifiers still work.
        self.assertEqual(instant.match("press Enter").keys, ("Return",))
        self.assertEqual(instant.match("press F12").keys, ("F12",))
        self.assertEqual(instant.match("press a").keys, ("a",))
        self.assertEqual(instant.match("press the delete key").keys, ("Delete",))

    def test_type_is_literal_only_when_safe(self):
        i = instant.match('type "hello world"')
        self.assertEqual((i.kind, i.text), ("type", "hello world"))
        i = instant.match("type hello world")
        self.assertEqual((i.kind, i.text), ("type", "hello world"))
        self.assertIsNone(instant.match("type a reply to Anna"))
        self.assertIsNone(instant.match("type the meeting notes and send them"))
        self.assertIsNone(instant.match("type hello\nworld"))
        self.assertIsNone(instant.match('type "' + "x" * 1001 + '"'))

    def test_click_requires_pointer_in_frame(self):
        self.assertEqual(instant.match("click").kind, "click")
        self.assertEqual(instant.match("double click").count, 2)
        self.assertEqual(instant.match("right click").button, "right")
        acts = instant.plan(instant.match("click"), 320, 200, pointer=(160, 100))
        self.assertEqual((acts[0].kind, acts[0].args), ("click", {"x": 160, "y": 100}))
        acts = instant.plan(instant.match("double click"), 320, 200, pointer=(5, 6))
        self.assertEqual(acts[0].kind, "double_click")
        acts = instant.plan(instant.match("right click"), 320, 200, pointer=(5, 6))
        self.assertEqual(acts[0].kind, "right_click")
        self.assertEqual(instant.plan(instant.match("click"), 320, 200, pointer=None), [])
        self.assertEqual(instant.plan(instant.match("click"), 320, 200, pointer=(400, 5)), [])

    def test_open_app_and_task_guards(self):
        self.assertEqual(instant.match("open Calculator").text, "Calculator")
        self.assertEqual(instant.match("open the Calculator app").text, "Calculator")
        self.assertIsNone(instant.match("open the settings and turn on dark mode"))
        self.assertIsNone(instant.match("open the Downloads folder"))
        self.assertIsNone(instant.match("open https://example.com"))
        self.assertIsNone(instant.match("open the settings page"))
        self.assertIsNone(instant.match("scroll down and open settings"))
        self.assertIsNone(instant.match("click the red button"))
        self.assertIsNone(instant.match(""))

    def test_undo_phrase_matches_only_standalone(self):
        from openskydive.safety import SafetyGuard
        for phrase in ("undo", "Undo!", "undo that.", "Take that back!",
                       "  UNDO  "):
            with self.subTest(phrase=phrase):
                intent = instant.match(phrase)
                self.assertIsNotNone(intent, phrase)
                self.assertEqual(intent.kind, "undo", phrase)
                acts = instant.plan(intent, 320, 200)
                self.assertEqual(len(acts), 1, phrase)
                self.assertEqual(acts[0].kind, "key", phrase)
                self.assertEqual(acts[0].args, {"keys": ["ctrl", "z"]}, phrase)
                self.assertEqual(SafetyGuard().check(acts[0]).verdict, "ok")
        for phrase in ("undo the settings change", "take that back to the store",
                       "undo that and open settings", "don't undo",
                       "undo everything in the folder"):
            with self.subTest(prose=phrase):
                intent = instant.match(phrase)
                self.assertTrue(intent is None or intent.kind != "undo",
                                phrase)
        self.assertEqual(instant.match("type undo").kind, "type")

    def test_press_chords_preserve_trailing_period(self):
        from openskydive.safety import SafetyGuard
        cases = [
            ("press ctrl+.", ("ctrl", ".")),
            ("press cmd+.", ("super", ".")),
            ("Press Cmd+.", ("super", ".")),
            ("press ctrl+alt+.", ("ctrl", "alt", ".")),
            ("press cmd++", ("super", "+")),
            ("press cmd++.", ("super", "+")),
            ("press ctrl+l.", ("ctrl", "l")),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                intent = instant.match(phrase)
                self.assertIsNotNone(intent, phrase)
                self.assertEqual(intent.keys, expected, phrase)
                self.assertNotEqual(intent.keys, ("super",), phrase)
                acts = instant.plan(intent, 320, 200)
                self.assertEqual(acts[0].kind, "key", phrase)
                self.assertEqual(SafetyGuard().check(acts[0]).verdict, "ok")
        acts = instant.plan(instant.match("press cmd+."), 320, 200)
        self.assertEqual(acts[0].args["modifiers"], ["super"])
        self.assertEqual(acts[0].args["key"], ".")
        self.assertEqual(acts[0].args["keys"], ["super", "."])

    def test_platform_shortcuts(self):
        self.assertEqual(instant.match("next tab", platform="macos").keys,
                         ("super", "Tab"))
        self.assertEqual(instant.match("zoom in", platform="linux").keys,
                         ("ctrl", "="))

    def test_parser_pr_fixes(self):
        # #1101 curly single and double quotes
        self.assertEqual(instant.match("type ‘hello’").text, "hello")
        self.assertEqual(instant.match("type “hello”").text, "hello")
        # #719 split the verb on any whitespace
        for text in ("press\tcmd+t", "press\u00a0cmd+t"):
            self.assertEqual(instant.match(text).keys, ("super", "t"), repr(text))
        for text in ("type\thello", "type\u00a0hello"):
            self.assertEqual(instant.match(text).text, "hello", repr(text))
        self.assertEqual(instant.match("open\tCalculator").text, "Calculator")
        self.assertEqual(instant.match("open\u00a0Calculator").text, "Calculator")
        # #1170 NFC-normalize before matching
        self.assertEqual(instant.match("open Cafe\u0301").text, "Café")
        self.assertEqual(instant.match("type cafe\u0301").text, "café")
        # #1161 literal '+' chords
        self.assertEqual(instant.match("press cmd++").keys, ("super", "+"))
        self.assertEqual(instant.match("press ctrl+alt++").keys,
                         ("ctrl", "alt", "+"))
        self.assertEqual(instant.match("press ctrl+plus").keys, ("ctrl", "+"))
        self.assertEqual(instant.match("press +").keys, ("+",))
        self.assertIsNone(instant.match("press +++"))
        self.assertIsNone(instant.match("press ++"))
        self.assertIsNone(instant.match("press + +"))
        self.assertEqual(instant.match("press ctrl + +").keys, ("ctrl", "+"))
        acts = instant.plan(instant.match("press ctrl++"), 320, 200)
        self.assertEqual((acts[0].args["modifiers"], acts[0].args["key"]),
                         (["ctrl"], "+"))
        # #642 right-modifier aliases
        self.assertEqual(instant.match("press rightctrl+t").keys, ("ctrl", "t"))
        self.assertEqual(instant.match("press rightalt+F4").keys, ("alt", "F4"))
        self.assertEqual(instant.match("press rightwin+l").keys, ("super", "l"))
        # #280 named punctuation and Backspace
        self.assertEqual(instant.match("press comma").keys, (",",))
        self.assertEqual(instant.match("press backtick").keys, ("`",))
        self.assertEqual(instant.match("press Backspace").keys, ("BackSpace",))
        self.assertEqual(instant.match("press bksp").keys, ("BackSpace",))

    def test_wtype_key_argv_literal_plus(self):
        self.assertEqual(
            WaylandInputBackend._wtype_key_argv(("ctrl", "+")),
            ["wtype", "-M", "ctrl", "+", "-m", "ctrl"])

    def test_press_chords_carry_modifiers_and_key_schema(self):
        cases = [
            ("press ctrl+alt+Delete", ["ctrl", "alt"], "Delete"),
            ("press alt+Delete", ["alt"], "Delete"),
            ("press shift+Delete", ["shift"], "Delete"),
            ("press ctrl+Delete", ["ctrl"], "Delete"),
            ("press ctrl+l", ["ctrl"], "l"),
            ("press Delete", [], "Delete"),
        ]
        for phrase, mods, key in cases:
            intent = instant.match(phrase)
            self.assertIsNotNone(intent, phrase)
            acts = instant.plan(intent, 320, 200)
            self.assertEqual(len(acts), 1, phrase)
            args = acts[0].args
            self.assertEqual(args["modifiers"], mods, phrase)
            self.assertEqual(args["key"], key, phrase)
            self.assertEqual(args["keys"], mods + [key], phrase)


class CountingProvider:
    name = "counting"

    def __init__(self, actions=None):
        self.calls = 0
        self.actions = list(actions or [])
        self.mode_hint = ""

    def plan(self, instruction, frame, history):
        self.calls += 1
        remaining = [a for a in self.actions if a.describe() not in history]
        return remaining[:1]


def make_session(**cfg):
    cfg.setdefault("fps", 50)
    cfg.setdefault("frame_wait_timeout", 0.1)
    backend = SyntheticInputBackend()
    provider = cfg.pop("provider", None) or CountingProvider()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        overlay=HeadlessOverlay(), config=SessionConfig(**cfg))
    return session, backend, provider


class TestSessionInstantCommands(unittest.TestCase):
    def test_instant_scroll_skips_provider_and_records_event(self):
        session, backend, provider = make_session()
        result = session.run_instruction("scroll down 2")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(result.executed, ["scroll amount=2 direction='down'"])
        self.assertEqual(len(backend.executed), 1)
        self.assertEqual(backend.executed[0].args,
                         {"direction": "down", "amount": 2})
        kinds = [ev.kind for ev in result.events]
        self.assertIn("instant", kinds)
        self.assertIn("executed", kinds)

    def test_instant_again_uses_last_scroll(self):
        session, backend, provider = make_session()
        session.run_instruction("scroll up 4")
        r = session.run_instruction("again")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(r.executed, ["scroll amount=4 direction='up'"])
        r = session.run_instruction("a little more")
        self.assertEqual(r.executed, ["scroll amount=2 direction='up'"])
        self.assertEqual(len(backend.executed), 3)
        self.assertEqual(backend.executed[-1].args["amount"], 2)

    def test_instant_type_press_click_open(self):
        session, backend, provider = make_session()
        r = session.run_instruction('type "hello world"')
        self.assertEqual(r.executed, ["type text='hello world'"])
        r = session.run_instruction("press ctrl+l")
        self.assertEqual(
            r.executed,
            ["key key='l' keys=['ctrl', 'l'] modifiers=['ctrl']"])
        r = session.run_instruction("click")
        self.assertEqual(r.executed, ["click x=160 y=100"])
        r = session.run_instruction("double click")
        self.assertEqual(r.executed, ["double_click x=160 y=100"])
        r = session.run_instruction("open Calculator")
        self.assertEqual(r.executed, ["open_app app='Calculator'"])
        self.assertEqual(provider.calls, 0)

    def test_disabled_instant_commands_still_go_to_provider(self):
        provider = CountingProvider([Action("scroll", {"direction": "down", "amount": 1}, "p")])
        session, backend, provider = make_session(provider=provider, instant_commands=False)
        r = session.run_instruction("scroll down 2")
        self.assertEqual(provider.calls, 2)  # action + follow-up planning step
        self.assertEqual(r.executed, ["scroll amount=1 direction='down'"])

    def test_task_sentence_goes_to_provider(self):
        provider = CountingProvider([Action("move", {"x": 3, "y": 4}, "p")])
        session, backend, provider = make_session(provider=provider)
        r = session.run_instruction("scroll down and open settings")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(r.executed, ["move x=3 y=4"])

    def test_undo_instant_command_executes_ctrl_z_without_provider(self):
        session, backend, provider = make_session()
        result = session.run_instruction("take that back.")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(len(backend.executed), 1)
        self.assertEqual(backend.executed[0].kind, "key")
        self.assertEqual(backend.executed[0].args.get("keys"),
                         ["ctrl", "z"])
        self.assertTrue(result.executed)

    def test_natural_press_phrases_go_to_provider(self):
        for phrase in ("press the button", "press save"):
            provider = CountingProvider([Action("click", {"x": 1, "y": 2}, "p")])
            session, backend, provider = make_session(provider=provider)
            r = session.run_instruction(phrase)
            self.assertGreater(provider.calls, 0, phrase)
            self.assertEqual(r.executed, ["click x=1 y=2"], phrase)

    def test_mode_hint_is_forwarded_to_provider(self):
        session, backend, provider = make_session(mode="guide")
        self.assertIn("Mode: guide", provider.mode_hint)
        session.run_instruction("click the Apply button")
        self.assertIn("Mode: guide", provider.mode_hint)


if __name__ == "__main__":
    unittest.main()
