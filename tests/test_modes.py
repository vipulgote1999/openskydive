import unittest

from openskydive.actions import Action
from openskydive.frames import SyntheticFrameSource
from openskydive.input_backends import SyntheticInputBackend
from openskydive.overlay import HeadlessOverlay
from openskydive.safety import SafetyGuard
from openskydive.session import AgentSession, SessionConfig


class ScriptedProvider:
    name = "scripted"

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def plan(self, instruction, frame, history):
        self.calls += 1
        remaining = [a for a in self.actions if a.describe() not in history]
        return remaining[:1]


def session_for(actions, **cfg):
    cfg.setdefault("fps", 50)
    cfg.setdefault("frame_wait_timeout", 0.1)
    backend = SyntheticInputBackend()
    overlay = HeadlessOverlay()
    provider = ScriptedProvider(actions)
    s = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        guard=SafetyGuard(), overlay=overlay,
        config=SessionConfig(**cfg))
    return s, backend, overlay, provider


class TestExecutionModes(unittest.TestCase):
    def test_invalid_mode_rejected(self):
        with self.assertRaises(ValueError):
            AgentSession(SyntheticFrameSource(320, 200), SyntheticInputBackend(),
                         ScriptedProvider([]), config=SessionConfig(mode="yolo"))

    def test_dry_run_previews_without_touching_desktop(self):
        click = Action("click", {"x": 12, "y": 34}, "p")
        scroll = Action("scroll", {"direction": "down", "amount": 2}, "p")
        annotate = Action("annotate", {"x": 10, "y": 20, "radius": 20, "label": "here"}, "p")
        s, backend, overlay, provider = session_for(
            [click, scroll, annotate], mode="dry-run", instant_commands=False)
        r = s.run_instruction("click the Apply button then annotate it")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.executed, ["annotate label='here' radius=20 x=10 y=20"])
        self.assertEqual(r.would_execute,
                         ["click x=12 y=34", "scroll amount=2 direction='down'"])
        kinds = [e.kind for e in r.events]
        self.assertEqual(kinds.count("dry-run"), 2)
        self.assertIn("overlay", kinds)
        self.assertTrue(any(e.get("kind") == "annotate" for e in overlay.events))
        # pointer did not move
        self.assertEqual(backend.pointer, (160, 100))

    def test_guide_mode_refuses_acting_commands(self):
        click = Action("click", {"x": 12, "y": 34}, "p")
        ann = Action("annotate", {"x": 12, "y": 34, "radius": 30, "label": "Save"}, "p")
        say = Action("speak", {"text": "Press Save."}, "p")
        s, backend, overlay, provider = session_for(
            [click, ann, say], mode="guide", instant_commands=False)
        r = s.run_instruction("click the Save button")
        self.assertEqual(backend.executed, [])
        self.assertEqual(len(r.blocked), 1)
        self.assertEqual(r.executed,
                         ["annotate label='Save' radius=30 x=12 y=34",
                          "speak text='Press Save.'"])
        kinds = [e.kind for e in r.events]
        self.assertIn("guide-refused", kinds)
        self.assertTrue(any(e.get("kind") == "annotate" for e in overlay.events))

    def test_guide_mode_refuses_instant_scroll(self):
        s, backend, overlay, provider = session_for([], mode="guide")
        r = s.run_instruction("scroll down")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.planned, 1)
        self.assertEqual(len(r.blocked), 1)
        self.assertEqual(provider.calls, 0)
        self.assertIn("guide-refused", [e.kind for e in r.events])

    def test_set_mode_switches_drive_and_dry_run(self):
        s, backend, overlay, provider = session_for(
            [Action("click", {"x": 5, "y": 6}, "p")], instant_commands=False)
        self.assertEqual(s.config.mode, "drive")
        s.set_mode("dry-run")
        r = s.run_instruction("click the button")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.would_execute, ["click x=5 y=6"])
        s.set_mode("drive")
        # history already has click, so give fresh session for drive check
        s2, backend2, overlay2, provider2 = session_for(
            [Action("click", {"x": 5, "y": 6}, "p")], instant_commands=False)
        r2 = s2.run_instruction("click the button")
        self.assertEqual(r2.executed, ["click x=5 y=6"])
        self.assertEqual(len(backend2.executed), 1)
        with self.assertRaises(ValueError):
            s2.set_mode("fly")

    def test_dry_run_summary_and_events_are_explicit(self):
        from openskydive.gui import _result_summary

        s, backend, overlay, provider = session_for(
            [Action("type", {"text": "hi"}, "p")], mode="dry-run", instant_commands=False)
        r = s.run_instruction("type the greeting")
        self.assertEqual(_result_summary(r), "Done (0 executed · 1 dry-run)")
        dry_events = [e for e in r.events if e.kind == "dry-run"]
        self.assertEqual(len(dry_events), 1)
        self.assertIn("sent no input", dry_events[0].text)

    def test_mode_switching_while_guide_prompt_forwarded(self):
        class HintProvider:
            name = "hint"
            def __init__(self):
                self.mode_hint = ""
            def plan(self, instruction, frame, history):
                return []
        provider = HintProvider()
        s = AgentSession(SyntheticFrameSource(320, 200), SyntheticInputBackend(),
                         provider, overlay=HeadlessOverlay(),
                         config=SessionConfig(mode="guide", instant_commands=False))
        s.run_instruction("where is the Save button?")
        self.assertIn("Mode: guide", provider.mode_hint)
        s.set_mode("drive")
        s.run_instruction("where is the Save button?")
        self.assertEqual(provider.mode_hint, "")


    def test_guide_refuses_and_dry_run_previews_open_url(self):
        url_action = Action("open_url", {"url": "https://www.youtube.com"}, "p")
        # Guide: refused before guard/execution, never touches browser.
        s, backend, overlay, provider = session_for(
            [url_action], mode="guide", instant_commands=False)
        r = s.run_instruction("open YouTube")
        self.assertEqual(backend.executed, [])
        self.assertEqual(r.executed, [])
        self.assertEqual(r.blocked, [url_action.describe()])
        self.assertIn("guide-refused", [e.kind for e in r.events])
        # Dry-run: real plan is previewed, no desktop/browser input.
        s2, backend2, overlay2, provider2 = session_for(
            [url_action], mode="dry-run", instant_commands=False)
        r2 = s2.run_instruction("open YouTube")
        self.assertEqual(backend2.executed, [])
        self.assertEqual(r2.executed, [])
        self.assertEqual(r2.would_execute, [url_action.describe()])
        self.assertIn("dry-run", [e.kind for e in r2.events])
        self.assertNotIn("executed", [e.kind for e in r2.events])


if __name__ == "__main__":
    unittest.main()
