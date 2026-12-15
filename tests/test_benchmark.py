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


if __name__ == "__main__":
    unittest.main()
