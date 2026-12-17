import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from openskydive.actions import Action
from openskydive.recipes import (
    RecipeProvider, RecipeStore, _build_parameterized, normalize_instruction,
)
from openskydive.verify import VerificationResult


GMAIL_INSTR = (
    "Draft an email in Gmail to alice@example.com with subject Quarterly "
    "Report and body Please review the report today. Do not send.")
GMAIL_ACTIONS = [
    {"kind": "open_url", "args": {"url": "https://mail.google.com/mail/u/0/#inbox?compose=new"}},
    {"kind": "wait", "args": {"seconds": 5}},
    {"kind": "type", "args": {"text": "alice@example.com"}},
    {"kind": "key", "args": {"keys": ["Return"]}},
    {"kind": "type", "args": {"text": "Quarterly Report"}},
    {"kind": "key", "args": {"keys": ["Tab"]}},
    {"kind": "type", "args": {"text": "Please review the report today"}},
    {"kind": "wait", "args": {"seconds": 1}},
]


class TestRecipeStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "recipes.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_recipe_roundtrip_and_persistence(self):
        store = RecipeStore(self.path)
        self.assertTrue(store.learn(GMAIL_INSTR, GMAIL_ACTIONS, verified=True))
        hit = store.lookup(GMAIL_INSTR)
        self.assertIsNotNone(hit)
        rid, actions = hit
        self.assertTrue(rid)
        self.assertEqual([a.kind for a in actions],
                         [a["kind"] for a in GMAIL_ACTIONS])
        self.assertEqual(actions[2].args["text"], "alice@example.com")
        self.assertTrue(all("recipe:" in a.source for a in actions))
        # Persisted and reloaded from disk.
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        store2 = RecipeStore(self.path)
        hit2 = store2.lookup(GMAIL_INSTR)
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2[0], rid)
        # stats/outcomes
        store2.record_success(rid)
        store3 = RecipeStore(self.path)
        self.assertEqual(store3.exact[normalize_instruction(GMAIL_INSTR).lower()]["uses"], 1)

    def test_parameterized_workflow_substitutes_new_values(self):
        store = RecipeStore(self.path)
        self.assertTrue(store.learn(GMAIL_INSTR, GMAIL_ACTIONS, verified=True))
        self.assertEqual(len(store.templates), 1)
        new_instr = (
            "Draft an email in Gmail to bob@example.org with subject Holiday "
            "Plans and body Let us meet tomorrow afternoon. Do not send.")
        hit = store.lookup(new_instr)
        self.assertIsNotNone(hit)
        _, actions = hit
        typed = [a.args["text"] for a in actions if a.kind == "type"]
        self.assertEqual(typed, [
            "bob@example.org", "Holiday Plans",
            "Let us meet tomorrow afternoon",
        ])
        # exact lookup for the original still works
        self.assertEqual(store.lookup(GMAIL_INSTR)[0],
                         store.exact[normalize_instruction(GMAIL_INSTR).lower()]["id"])

    def test_maps_query_workflow_parameterization(self):
        instr = ("Open Google Maps in Chrome, search for Pune, and confirm "
                 "the map showing Pune is visible.")
        actions = [
            {"kind": "open_app", "args": {"app": "Google Chrome"}},
            {"kind": "wait", "args": {"seconds": 2}},
            {"kind": "key", "args": {"keys": ["ctrl", "l"]}},
            {"kind": "type", "args": {"text": "https://www.google.com/maps/search/Pune"}},
            {"kind": "key", "args": {"keys": ["Return"]}},
            {"kind": "wait", "args": {"seconds": 3}},
        ]
        store = RecipeStore(self.path)
        self.assertTrue(store.learn(instr, actions, verified=True))
        hit = store.lookup(
            "Open Google Maps in Chrome, search for Mumbai, and confirm the "
            "map showing Mumbai is visible.")
        self.assertIsNotNone(hit)
        _, acts = hit
        self.assertIn("Mumbai", acts[3].args["text"])
        self.assertNotIn("Pune", acts[3].args["text"])

    def test_refuses_unverified_and_secret_and_pointer_recipes(self):
        good = [Action("wait", {"seconds": 0}, "p")]
        store = RecipeStore(self.path)
        self.assertFalse(store.learn("wait a moment", good, verified=False))
        self.assertIsNone(store.lookup("wait a moment"))
        secret_instr = "Use Authorization: Bearer abcdefghijklmnop to continue"
        self.assertFalse(store.learn(secret_instr, good, verified=True))
        self.assertIsNone(store.lookup(secret_instr))
        click_instr = "Click the button at 100,200"
        click_actions = [{"kind": "click", "args": {"x": 100, "y": 200}}]
        self.assertFalse(store.learn(click_instr, click_actions, verified=True))
        self.assertIsNone(store.lookup(click_instr))

    def test_failure_removes_learned_recipe_and_corrupt_file_is_safe(self):
        store = RecipeStore(self.path)
        self.assertTrue(store.learn(GMAIL_INSTR, GMAIL_ACTIONS, verified=True))
        rid = store.lookup(GMAIL_INSTR)[0]
        store.record_failure(rid)
        self.assertIsNone(store.lookup(GMAIL_INSTR))
        self.assertEqual(store.templates, [])
        self.path.write_text("{not-json")
        store2 = RecipeStore(self.path)
        self.assertEqual(store2.stats()["exact"], 0)

    def test_miss_is_empty(self):
        store = RecipeStore(self.path)
        self.assertIsNone(store.lookup("something never learned"))

    def test_duplicate_learning_updates_without_growing_templates(self):
        store = RecipeStore(self.path)
        for _ in range(3):
            self.assertTrue(store.learn(GMAIL_INSTR, GMAIL_ACTIONS, verified=True))
        self.assertEqual(store.stats()["exact"], 1)
        self.assertEqual(store.stats()["templates"], 1)


class _FakeInner:
    name = "fake-provider"

    def __init__(self, batches=None):
        self.calls = 0
        self.batches = list(batches or [])
        self.cleared = 0

    def plan(self, instruction, frame, history):
        self.calls += 1
        if self.batches:
            return self.batches.pop(0)
        return []

    def plan_stream(self, instruction, frames, history):
        return self.plan(instruction, frames[-1] if frames else None, history)

    def clear_caches(self):
        self.cleared += 1


class TestRecipeProvider(unittest.TestCase):
    def test_hit_replays_all_actions_without_calling_inner(self):
        with tempfile.TemporaryDirectory() as d:
            store = RecipeStore(Path(d) / "r.json")
            actions = [Action("open_app", {"app": "Files"}),
                       Action("wait", {"seconds": 0}),
                       Action("key", {"keys": ["Return"]})]
            store.learn("Open Files", actions, verified=True)
            inner = _FakeInner()
            prov = RecipeProvider(inner, store)
            out = [prov.plan("Open Files", None, []) for _ in range(4)]
            self.assertEqual([[a.kind for a in x] for x in out],
                             [["open_app"], ["wait"], ["key"], []])
            self.assertEqual(inner.calls, 0)
            self.assertEqual(prov.last_recipe_id,
                             store.lookup("Open Files")[0])
            # After completion, same instruction delegates to inner replan.
            out2 = prov.plan("Open Files", None, [])
            self.assertEqual(inner.calls, 1)
            self.assertEqual(out2, [])

    def test_miss_looks_up_once_and_delegates(self):
        with tempfile.TemporaryDirectory() as d:
            store = RecipeStore(Path(d) / "r.json")
            lookups = {"n": 0}
            orig = store.lookup
            def counting(ins):
                lookups["n"] += 1
                return orig(ins)
            store.lookup = counting
            inner = _FakeInner([[Action("wait", {"seconds": 0})],
                                [Action("wait", {"seconds": 0})], []])
            prov = RecipeProvider(inner, store)
            prov.plan("new task", None, [])
            prov.plan("new task", None, [])
            prov.plan("new task", None, [])
            self.assertEqual(lookups["n"], 1)
            self.assertEqual(inner.calls, 3)

    def test_clear_caches_resets_state(self):
        with tempfile.TemporaryDirectory() as d:
            store = RecipeStore(Path(d) / "r.json")
            store.learn("Open Files", [Action("open_app", {"app": "Files"})],
                        verified=True)
            inner = _FakeInner()
            prov = RecipeProvider(inner, store)
            prov.plan("Open Files", None, [])
            prov.clear_caches()
            self.assertIsNone(prov.last_recipe_id)
            prov.plan("Open Files", None, [])
            self.assertEqual(inner.calls, 0)  # re-hit after reset


class _VerifyTrue:
    name = "always-true"
    def verify(self, instruction, frame=None, history=None,
               result_events=None, attempts=1):
        return VerificationResult(verified=True, reason="ok",
                                  confidence=0.99, backend="fake")


class _WaitProvider:
    name = "wait-provider"
    def __init__(self):
        self.calls = 0
    def plan(self, instruction, frame, history):
        self.calls += 1
        if self.calls == 1:
            return [Action("wait", {"seconds": 0}, "p")]
        return []


class TestSessionRecipeIntegration(unittest.TestCase):
    def test_verified_success_is_learned_and_replayed_without_provider(self):
        from openskydive.frames import SyntheticFrameSource
        from openskydive.input_backends import SyntheticInputBackend
        from openskydive.overlay import HeadlessOverlay
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        with tempfile.TemporaryDirectory() as d:
            store = RecipeStore(Path(d) / "recipes.json")
            prov = _WaitProvider()
            session = AgentSession(
                SyntheticFrameSource(160, 120), SyntheticInputBackend(),
                prov, guard=SafetyGuard(), overlay=HeadlessOverlay(),
                config=SessionConfig(fps=50, first_frame_timeout=2.0,
                                     instant_commands=False,
                                     verifier=_VerifyTrue()))
            session.recipe_store = store
            r1 = session.run_instruction("wait briefly")
            self.assertTrue(r1.verified)
            self.assertIsNotNone(store.lookup("wait briefly"))
            # Wrap provider: second identical instruction replays recipe.
            session.provider = RecipeProvider(prov, store)
            calls_before = prov.calls
            r2 = session.run_instruction("wait briefly")
            self.assertTrue(r2.verified)
            self.assertEqual(prov.calls, calls_before)
            # Outcome recorded as success.
            entry = next(iter(store.exact.values()))
            self.assertGreaterEqual(entry["successes"], 1)


if __name__ == "__main__":
    unittest.main()
