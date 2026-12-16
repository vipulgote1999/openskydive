import time
import unittest

from openskydive import instant
from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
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

    def test_platform_shortcuts(self):
        self.assertEqual(instant.match("next tab", platform="macos").keys,
                         ("super", "Tab"))
        self.assertEqual(instant.match("zoom in", platform="linux").keys,
                         ("ctrl", "="))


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
        self.assertEqual(r.executed, ["key keys=['ctrl', 'l']"])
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

    def test_mode_hint_is_forwarded_to_provider(self):
        session, backend, provider = make_session(mode="guide")
        self.assertIn("Mode: guide", provider.mode_hint)
        session.run_instruction("click the Apply button")
        self.assertIn("Mode: guide", provider.mode_hint)


if __name__ == "__main__":
    unittest.main()
