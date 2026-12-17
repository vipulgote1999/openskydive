import json
import os
import tempfile
import unittest
from pathlib import Path

from openskydive.app_notes import (
    AppNotes, AppNotesError, MAX_APPS, MAX_CHARS, MAX_LINES, app_key,
)


class TestAppNotesStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notes = AppNotes(Path(self.tmp.name) / "app-notes.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_for_app_case_suffix_and_match(self):
        stored, lines = self.notes.add("Gmail", "Keep replies short.")
        self.assertEqual((stored, lines), ("Gmail", ["Keep replies short."]))
        self.assertEqual(app_key("Mail.app"), "mail")
        self.assertEqual(self.notes.for_app("gmail"), ("Gmail", ["Keep replies short."]))
        self.assertEqual(self.notes.for_terms(
            ["Inbox (2) - Gmail - Google Chrome", "Google-chrome"]),
            ("Gmail", ["Keep replies short."]))
        block = self.notes.prompt_block(["Gmail - Google Chrome"])
        self.assertIn("App notes for active app (Gmail)", block)
        self.assertIn("Keep replies short.", block)
        self.assertIsNone(self.notes.for_terms(["Mailspring"]))

    def test_duplicate_and_caps(self):
        for i in range(MAX_LINES):
            self.notes.add("Mail", f"note {i}")
        with self.assertRaises(AppNotesError):
            self.notes.add("Mail", "note 0")  # duplicate
        with self.assertRaises(AppNotesError):
            self.notes.add("Mail", "one too many")
        with self.assertRaises(AppNotesError):
            self.notes.add("Mail", "x" * (MAX_CHARS + 1))
        with self.assertRaises(AppNotesError):
            self.notes.add("", "text")
        with self.assertRaises(AppNotesError):
            self.notes.add("Mail", "line\nbreak")

    def test_max_apps_and_remove_clear(self):
        for i in range(MAX_APPS):
            self.notes.add(f"App{i}", f"note {i}")
        with self.assertRaises(AppNotesError):
            self.notes.add("Extra", "no room")
        self.assertEqual(self.notes.remove("app3"), "App3")
        self.assertIsNone(self.notes.for_app("App3"))
        self.notes.add("Extra", "now room")
        self.assertEqual(self.notes.for_app("extra")[0], "Extra")
        self.notes.clear()
        self.assertEqual(self.notes.all(), {})
        self.assertFalse(self.notes.path.exists())

    def test_file_permissions_and_corrupt_file_safe(self):
        self.notes.add("Calculator", "Use the keyboard.")
        self.assertEqual(self.notes.path.stat().st_mode & 0o777, 0o600)
        raw = json.loads(self.notes.path.read_text())
        self.assertEqual(raw, {"version": 1,
                               "apps": {"Calculator": ["Use the keyboard."]}})
        self.notes.path.write_text("{broken")
        self.assertIsNone(self.notes.for_app("Calculator"))
        self.assertIsNone(self.notes.prompt_block(["Calculator"]))
        with self.assertRaises(AppNotesError):
            self.notes.add("Calculator", "new note")
        self.notes.path.write_text(json.dumps({"version": 99, "apps": {}}))
        self.assertIsNone(self.notes.for_app("Calculator"))

    def test_hand_edited_file_is_clamped(self):
        self.notes.path.write_text(json.dumps({
            "version": 1,
            "apps": {"Mail": [f"n{i}" for i in range(20)],
                     "": ["bad"], "X": ["y" * (MAX_CHARS + 5), "ok"]},
        }))
        all_notes = self.notes.all()
        self.assertEqual(len(all_notes["Mail"]), MAX_LINES)
        self.assertEqual(all_notes["X"], ["ok"])


class TestAppNotesSessionAndCli(unittest.TestCase):
    def test_session_syncs_notes_hint_for_active_app(self):
        from openskydive.frames import SyntheticFrameSource
        from openskydive.input_backends import SyntheticInputBackend
        from openskydive.overlay import HeadlessOverlay
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        class CaptureProvider:
            name = "capture"
            def __init__(self):
                self.notes_hint = ""
                self.seen_hint = None
                self.mode_hint = ""
            def plan(self, instruction, frame, history):
                self.seen_hint = getattr(self, "app_notes_hint", "")
                return []

        with tempfile.TemporaryDirectory() as d:
            notes = AppNotes(Path(d) / "notes.json")
            notes.add("Calculator", "Use keyboard input only.")
            prov = CaptureProvider()
            session = AgentSession(
                SyntheticFrameSource(160, 120), SyntheticInputBackend(),
                prov, guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, first_frame_timeout=2.0,
                                     instant_commands=False))
            session.app_notes = notes
            session._active_window_terms = lambda: ["Calculator"]
            session.run_instruction("do the calculator task")
            self.assertIn("Use keyboard input only.", prov.seen_hint)

    def test_cli_resolve_app_notes_flags(self):
        import argparse
        import openskydive.cli as cli
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "notes.json"
            args = argparse.Namespace(app_note=["Calculator=Use keyboard"],
                                      forget_app_notes=["Old"])
            session = type("S", (), {})()
            notices = []
            with patch_env({"OPENSKYDIVE_APP_NOTES_FILE": str(path)}):
                cli._resolve_app_notes(args, session, notices)
            self.assertTrue(path.exists())
            self.assertEqual(session.app_notes.for_app("Calculator")[1],
                             ["Use keyboard"])
            self.assertTrue(any("app note added" in n for n in notices))

    def test_provider_notes_part_present(self):
        from openskydive.providers import OpenAICompatibleProvider
        p = object.__new__(OpenAICompatibleProvider)
        p.app_notes_hint = "App notes for active app (Calculator):\n- Use keyboard."
        part = p._app_notes_part()
        self.assertEqual(part["type"], "text")
        self.assertIn("Use keyboard", part["text"])
        p.app_notes_hint = ""
        self.assertIsNone(p._app_notes_part())


class patch_env:
    def __init__(self, updates):
        self.updates = updates
        self.saved = {}
    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in self.updates}
        os.environ.update(self.updates)
        return self
    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
