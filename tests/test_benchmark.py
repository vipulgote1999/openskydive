import unittest

from openskydive.benchmark import format_report, run_benchmark


class TestBenchmark(unittest.TestCase):
    def test_benchmark_tasks_all_pass(self):
        report = run_benchmark(grab_reps=5)
        self.assertTrue(report["all_passed"], report["tasks"])
        self.assertGreater(report["frame_grab_median_ms"], 0)
        names = {t["name"] for t in report["tasks"]}
        self.assertEqual(names, {"open-and-type", "click-coords",
                                 "circle-and-type", "risky-denied"})

    def test_format_report(self):
        text = format_report(run_benchmark(grab_reps=3))
        self.assertIn("frame grab median", text)
        self.assertIn("ALL PASS: True", text)

    def test_reaction_benchmark_measures_dot_reactions(self):
        # OSWorld-style reaction harness (F14): synthetic target box
        # appears/moves; the loop must perceive→plan→click. Report
        # carries median reaction ms + clicks/min in the same units
        # as OpenAI's published eval video (Default ~278 ms / 210 per
        # min, Fastest ~178 ms / 322 per min) — local pipeline only.
        from openskydive.benchmark import (
            REACTION_TARGETS, format_reaction_report, run_reaction_benchmark,
        )
        report = run_reaction_benchmark(clicks=5)
        self.assertGreaterEqual(report["clicks"], 4)
        self.assertGreater(report["median_reaction_ms"], 0)
        self.assertAlmostEqual(
            report["clicks_per_minute"],
            60000.0 / report["median_reaction_ms"], delta=2.0)
        self.assertEqual(REACTION_TARGETS["skydive_default"]["median_ms"], 278)
        self.assertEqual(REACTION_TARGETS["skydive_fastest"]["median_ms"], 178)
        text = format_reaction_report(report)
        self.assertIn("278", text)
        self.assertIn("clicks/min", text)

    def test_scored_benchmark_multi_step_tasks(self):
        # OSWorld-style scored harness (F14, local): multi-action
        # sequences pass only on the exact ordered executed-kind
        # sequence, with per-step latency recorded; includes a
        # fixture-transport provider task (real provider interface).
        from openskydive.benchmark import (
            SCORED_TASKS, format_scored_report, run_scored_benchmark,
        )
        report = run_scored_benchmark()
        self.assertTrue(report["all_passed"], report["tasks"])
        self.assertEqual(report["total"], len(SCORED_TASKS))
        self.assertEqual(report["score"], report["total"])
        multi = [t for t in report["tasks"] if len(t["expected"]) >= 2]
        self.assertGreaterEqual(len(multi), 3)
        for t in multi:
            self.assertEqual(t["actual"], t["expected"], t)
            self.assertIsNotNone(t["step_median_ms"], t)
            self.assertEqual(len(t["action_latencies_ms"]),
                             len(t["expected"]), t)
        providers = {t["provider"] for t in report["tasks"]}
        self.assertIn("mock", providers)
        self.assertIn("fixture-transport", providers)
        text = format_scored_report(report)
        self.assertIn(f"SCORE: {report['score']}/{report['total']}", text)
        self.assertIn("PASS", text)

    def test_live_benchmark_requires_display(self):
        import os
        from openskydive.benchmark import run_live_benchmark
        from openskydive.frames import BackendUnavailable
        saved = os.environ.pop("DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                run_live_benchmark()
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved

    def test_live_wayland_requires_display(self):
        import os
        from openskydive.benchmark import run_live_wayland_benchmark
        from openskydive.frames import BackendUnavailable
        saved = os.environ.pop("WAYLAND_DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                run_live_wayland_benchmark()
        finally:
            if saved is not None:
                os.environ["WAYLAND_DISPLAY"] = saved


    def test_measure_fixture_http_latency(self):
        from openskydive.benchmark import measure_fixture_http_latency
        self.assertGreater(measure_fixture_http_latency(reps=3), 0)


    def test_format_live_session_report(self):
        from openskydive.benchmark import format_live_session_report
        text = format_live_session_report({
            "mode": "live-session", "passed": True, "elapsed_s": 1.5,
            "step_median_ms": 42.0, "frames_consumed": 3,
            "executed": ["type text='x'"]})
        self.assertIn("PASS portal-session-loop", text)
        self.assertIn("ALL PASS: True", text)


    def test_format_live_x11_session_report(self):
        from openskydive.benchmark import format_live_x11_session_report
        text = format_live_x11_session_report({
            "mode": "live-x11-session", "passed": True, "elapsed_s": 1.25,
            "step_median_ms": 30.0, "frames_consumed": 2,
            "executed": ["type text='x\\n'"]})
        self.assertIn("PASS x11-session-loop", text)
        self.assertIn("ALL PASS: True", text)

    def test_live_x11_session_requires_display(self):
        import os
        from openskydive.benchmark import run_live_x11_session_benchmark
        from openskydive.frames import BackendUnavailable
        saved = os.environ.pop("DISPLAY", None)
        try:
            with self.assertRaises(BackendUnavailable):
                run_live_x11_session_benchmark()
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


    def test_measure_dexter_bridge_latency(self):
        from openskydive.benchmark import measure_dexter_bridge_latency
        self.assertGreater(measure_dexter_bridge_latency(reps=3), 0)


    def test_format_live_portal_http_session_report(self):
        from openskydive.benchmark import (
            format_live_portal_http_session_report)
        text = format_live_portal_http_session_report({
            "mode": "live-portal-http-session", "passed": True,
            "elapsed_s": 12.5, "step_median_ms": 900.0,
            "frames_consumed": 3,
            "executed": ["type {text='echo x'}"]})
        self.assertIn("live-portal-http-session", text)
        self.assertIn("PASS portal-http-session-loop", text)
        self.assertIn("elapsed=12.5s", text)


    def test_format_live_x11_http_session_report(self):
        from openskydive.benchmark import (
            format_live_x11_http_session_report)
        text = format_live_x11_http_session_report({
            "mode": "live-x11-http-session", "passed": True,
            "elapsed_s": 3.25, "step_median_ms": 500.0,
            "frames_consumed": 4, "executed": ["type text='echo x'"]})
        self.assertIn("live-x11-http-session", text)
        self.assertIn("PASS x11-http-session-loop", text)


    def test_dexter_session_benchmark_runs_bridge(self):
        from openskydive.benchmark import (
            format_dexter_session_report, run_dexter_session_benchmark)
        report = run_dexter_session_benchmark()
        self.assertTrue(report["passed"], report)
        text = format_dexter_session_report(report)
        self.assertIn("dexter-session", text)
        self.assertIn("PASS dexter-session-loop", text)


    def test_realtime_session_benchmark_runs(self):
        from openskydive.benchmark import (
            format_realtime_session_report, run_realtime_session_benchmark)
        report = run_realtime_session_benchmark()
        self.assertTrue(report["passed"], report)
        text = format_realtime_session_report(report)
        self.assertIn("realtime-session", text)
        self.assertIn("PASS realtime-session-loop", text)


    def test_fallback_session_benchmark_runs(self):
        from openskydive.benchmark import (
            format_fallback_session_report, run_fallback_session_benchmark)
        report = run_fallback_session_benchmark()
        self.assertTrue(report["passed"], report)
        text = format_fallback_session_report(report)
        self.assertIn("fallback-session", text)
        self.assertIn("PASS fallback-session-loop", text)


if __name__ == "__main__":
    unittest.main()
