import os
import unittest

from openskydive.privacy import (
    CROP_PADDING,
    FRAME_NOT_BOUND,
    NO_COMPOSITE_DAMAGE_MESSAGE,
    NO_COMPOSITE_OR_DAMAGE,
    NO_TARGET_PIXELS,
    NO_TARGET_WINDOW,
    PRIVATE_NEEDS_TARGET,
    TARGET_EXITED,
    WINDOW_OUTSIDE_PLAN,
    CapturePlan,
    CaptureScope,
    FrameGuard,
    NoTargetWindow,
    PaintTracker,
    PrivacyError,
    ProcessProbe,
    TargetBinding,
    TargetCandidate,
    black_canvas,
    binding_from_any,
    clamp_rect,
    exe_name,
    merge_candidates,
    names,
    paste_rgb,
    plan_capture,
    region_clip_for_rect,
    resolve_target,
    start_time_from_stat,
)


APP = TargetBinding(pid=42, start_time=1000, name="FixtureApp")
OTHER = TargetBinding(pid=7, start_time=5, name="OtherApp")
REUSED = TargetBinding(pid=42, start_time=2000, name="FixtureApp")


class FakeProbe:
    def __init__(self, value):
        self.value = value

    def start_time(self, pid):
        return self.value


class TestProcessIdentity(unittest.TestCase):
    def test_start_time_from_stat_handles_parens_and_spaces(self):
        stat = (
            "4242 (my app) (x)) S 1 4242 4242 0 -1 4194560 1000 0 0 0 "
            "12 3 0 0 20 0 4 0 987654 123456789 2000"
        )
        self.assertEqual(start_time_from_stat(stat), 987654)
        self.assertIsNone(start_time_from_stat("garbage"))
        self.assertIsNone(start_time_from_stat("1 (x) S 1 2"))
        self.assertIsNone(start_time_from_stat("1 (x)) S " + "0 " * 18 + "-5 "))
        self.assertIsNone(start_time_from_stat(None))

    def test_exe_name_strips_deleted_and_handles_pid(self):
        self.assertEqual(exe_name("/usr/bin/gedit"), "gedit")
        self.assertEqual(exe_name("/opt/app/bin/app (deleted)"), "app")
        self.assertIsNone(exe_name("/"))
        self.assertIsNone(exe_name(99999995))

    def test_process_probe_injectable_over_fake_proc(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            p = os.path.join(root, "42")
            os.makedirs(p)
            stat = ("42 (my app) S " + " ".join(["0"] * 18)
                    + " 987654 0 0")
            with open(os.path.join(p, "stat"), "w", encoding="utf-8") as fh:
                fh.write(stat)
            with open(os.path.join(p, "comm"), "w", encoding="utf-8") as fh:
                fh.write("my app\n")
            os.symlink("/opt/x/y (deleted)", os.path.join(p, "exe"))
            probe = ProcessProbe(root)
            self.assertEqual(probe.start_time(42), 987654)
            self.assertEqual(probe.comm(42), "my app")
            self.assertEqual(probe.exe_name(42), "y")
            self.assertEqual(probe.names(42), ["my app", "y"])
            self.assertTrue(probe.pid_alive(42))
            self.assertEqual(names(42, root), ["my app", "y"])
            self.assertEqual(exe_name(42, root), "y")
            self.assertIsNone(probe.start_time(99))
            self.assertEqual(probe.names(99), [])

    def test_process_probe_stat_malformed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            p = os.path.join(root, "7")
            os.makedirs(p)
            with open(os.path.join(p, "stat"), "w", encoding="utf-8") as fh:
                fh.write("not a stat")
            self.assertIsNone(ProcessProbe(root).start_time(7))
            self.assertFalse(ProcessProbe(root).pid_alive(7))


class TestTargetResolution(unittest.TestCase):
    def setUp(self):
        self.list = merge_candidates([
            TargetCandidate(pid=10, name="gedit", exe="/usr/bin/gedit",
                            start_time=100),
            TargetCandidate(pid=10, name="org.gnome.gedit",
                            exe="/usr/bin/gedit", start_time=100),
            TargetCandidate(pid=20, name="firefox", start_time=200),
            TargetCandidate(pid=30, name="firefox", start_time=300),
        ])

    def test_exact_name_case_insensitive_and_pid(self):
        binding = resolve_target("GEdit", self.list)
        self.assertEqual((binding.pid, binding.start_time), (10, 100))
        self.assertEqual(resolve_target("org.gnome.gedit", self.list).pid, 10)
        self.assertEqual(resolve_target("pid:30", self.list).pid, 30)
        self.assertEqual(resolve_target(" pid:30 ", self.list).pid, 30)

    def test_empty_ambiguous_and_not_found_errors(self):
        with self.assertRaises(PrivacyError) as ctx:
            resolve_target(" ", self.list)
        self.assertEqual(str(ctx.exception), "--private needs an app name")
        with self.assertRaises(PrivacyError) as ctx:
            resolve_target("firefox", self.list)
        self.assertIn("running instances; pick one with --private pid:N",
                      str(ctx.exception))
        self.assertIn("2 running instances", str(ctx.exception))
        with self.assertRaises(PrivacyError) as ctx:
            resolve_target("vim", self.list)
        self.assertIn("no app", str(ctx.exception))
        with self.assertRaises(PrivacyError) as ctx:
            resolve_target("pid:x", self.list)
        self.assertEqual(str(ctx.exception), "pid:N needs a number")
        with self.assertRaises(PrivacyError):
            resolve_target("pid:99", self.list)

    def test_candidate_names_and_binding(self):
        cand = TargetCandidate(pid=5, name="App", exe="/opt/App (deleted)",
                               start_time=9, window_id=77)
        self.assertIn("App", cand.names)
        binding = cand.binding
        self.assertEqual(binding.pid, 5)
        self.assertEqual(binding.start_time, 9)
        self.assertEqual(binding.window_id, 77)
        inferred = TargetCandidate(owner={"pid": 5, "start_time": 9},
                                   names=["App"])
        self.assertEqual(inferred.pid, 5)
        self.assertEqual(inferred.start_time, 9)
        self.assertEqual(binding_from_any({"owner": APP}), APP)
        self.assertEqual(binding_from_any(cand), binding)

    def test_prefix_ambiguous_matches_use_running_instances_error(self):
        candidates = [
            TargetCandidate(pid=1, name="firefox", start_time=10),
            TargetCandidate(pid=2, name="firefox-esr", start_time=20),
        ]
        with self.assertRaises(PrivacyError) as ctx:
            resolve_target("fire", candidates)
        self.assertIn("running instances; pick one with --private pid:N",
                      str(ctx.exception))


class TestCapturePlanning(unittest.TestCase):
    def test_scope_helpers(self):
        private = CaptureScope(APP)
        self.assertTrue(private.is_private)
        self.assertFalse(private.full_screen)
        self.assertFalse(CaptureScope(mode="full").is_private)
        self.assertFalse(CaptureScope(display=1).is_private)

    def test_full_screen_plan(self):
        plan = plan_capture((1920, 1080), [], CaptureScope(mode="full"))
        self.assertEqual(plan.region, (0, 0, 1920, 1080))
        self.assertIsNone(plan.keep)
        self.assertIsNone(plan.windows)
        self.assertIsInstance(plan, CapturePlan)

    def test_private_plan_crops_unions_and_clamps_with_padding(self):
        scope = CaptureScope(binding=APP)
        windows = [
            {"owner": APP, "rect": [100, 100, 400, 300], "on_screen": True},
            {"owner": APP, "rect": [600, 120, 100, 100], "on_screen": True},
            {"owner": OTHER, "rect": [0, 0, 1920, 1080], "on_screen": True},
            {"owner": REUSED, "rect": [50, 50, 10, 10], "on_screen": True},
            {"owner": APP, "rect": [900, 900, 50, 50], "on_screen": False},
        ]
        plan = plan_capture((1920, 1080), windows, scope)
        self.assertEqual(plan.region, (92, 92, 616, 316))
        self.assertEqual(plan.windows, 2)
        self.assertEqual(len(plan.keep), 2)
        self.assertEqual(CROP_PADDING, 8)
        self.assertEqual(plan.region, plan.bbox)

    def test_plan_clamps_to_canvas_and_handles_plain_rects(self):
        scope = CaptureScope(binding=APP)
        plan = plan_capture((100, 80), [(0, 0, 20, 10), (90, 70, 50, 50)],
                            scope, padding=8)
        self.assertEqual(plan.region, (0, 0, 100, 80))
        self.assertEqual(plan.keep, [(0, 0, 20, 10), (90, 70, 10, 10)])
        # All kept rects are clipped to canvas bounds.
        for rect in plan.keep:
            self.assertGreater(rect[2], 0)
            self.assertGreater(rect[3], 0)

    def test_plan_no_target_raises_no_target_window(self):
        scope = CaptureScope(binding=APP)
        with self.assertRaises(NoTargetWindow) as ctx:
            plan_capture((200, 200), [], scope)
        self.assertEqual(str(ctx.exception), NO_TARGET_WINDOW)
        with self.assertRaises(NoTargetWindow) as ctx:
            plan_capture(
                (200, 200),
                [{"owner": OTHER, "rect": [10, 10, 20, 20]}], scope)
        self.assertEqual(str(ctx.exception), "no target window")
        with self.assertRaises(NoTargetWindow):
            plan_capture((200, 200), [(-50, -50, 10, 10)], scope)

    def test_plan_min_rect_and_padding(self):
        scope = CaptureScope(binding=APP)
        plan = plan_capture((300, 300), [(100, 100, 20, 20)], scope,
                            padding=4, min_rect=(90, 90, 80, 80))
        self.assertEqual(plan.region, (90, 90, 80, 80))
        self.assertEqual(plan.keep, [(100, 100, 20, 20)])

    def test_clamp_rect(self):
        self.assertIsNone(clamp_rect((10, 10, 0, 5), (100, 100)))
        self.assertEqual(clamp_rect((-5, 90, 20, 20), (100, 100)),
                         (0, 90, 15, 10))
        self.assertIsNone(clamp_rect((200, 200, 10, 10), (100, 100)))

    def test_black_canvas_and_paste_only_inside_clip(self):
        canvas = black_canvas(4, 4)
        self.assertEqual(canvas, bytearray(4 * 4 * 3))
        white = bytes([255]) * (3 * 3 * 3)
        written = paste_rgb(canvas, (4, 4), white, (3, 3), (1, 1),
                            (1, 1, 2, 2))
        self.assertEqual(written, 4)
        lit = [i for i in range(16)
               if canvas[i * 3:i * 3 + 3] == b"\xff\xff\xff"]
        self.assertEqual(lit, [5, 6, 9, 10])
        self.assertEqual(paste_rgb(canvas, (4, 4), white, (3, 3),
                                   (10, 10), (0, 0, 4, 4)), 0)
        self.assertEqual(paste_rgb(canvas, (4, 4), white[:5], (3, 3),
                                   (0, 0), (0, 0, 4, 4)), 0)

    def test_region_clip_for_rect_inside_and_outside_plan(self):
        scope = CaptureScope(binding=APP)
        plan = plan_capture((100, 100), [(20, 30, 10, 10)], scope,
                            padding=8)
        clip = region_clip_for_rect((20, 30, 10, 10), plan)
        self.assertEqual(clip, (8, 8, 10, 10))
        self.assertIsNone(region_clip_for_rect((0, 0, 5, 5), plan))

    def test_paint_tracker_requires_full_coverage_and_resets(self):
        tracker = PaintTracker()
        self.assertFalse(tracker.painted(7))
        tracker.on_damage(7, (0, 0, 100, 100))
        self.assertFalse(tracker.painted(7))
        tracker.track(7, (0, 20, 400, 300), (400, 320))
        self.assertFalse(tracker.painted(7))
        tracker.on_damage(7, (0, 20, 400, 150))
        self.assertFalse(tracker.painted(7))
        tracker.on_damage(7, (0, 170, 400, 150))
        self.assertTrue(tracker.painted(7))
        tracker.on_configure(7, 400, 320)
        self.assertTrue(tracker.painted(7))
        tracker.on_configure(7, 500, 320)
        self.assertFalse(tracker.painted(7))
        tracker.on_damage(7, (0, 0, 500, 320))
        self.assertTrue(tracker.painted(7))
        tracker.on_map_change(7)
        self.assertFalse(tracker.painted(7))
        self.assertEqual(tracker.keep_painted([(7, "a")]), [])
        tracker.forget(7)
        self.assertFalse(tracker.tracked(7))


class TestFrameGuard(unittest.TestCase):
    def test_full_screen_allows_everything(self):
        guard = FrameGuard(CaptureScope(mode="full"))
        self.assertTrue(guard.allow(None, FakeProbe(None)))
        self.assertIsNone(guard.tripped)

    def test_valid_target_and_owner_forms(self):
        alive = FakeProbe(1000)
        for owner in (
            APP,
            {"pid": 42, "start_time": 1000},
            {"owner": {"pid": 42, "start_time": 1000}},
        ):
            guard = FrameGuard(CaptureScope(binding=APP))
            self.assertTrue(guard.allow(owner, alive), owner)
        guard = FrameGuard(CaptureScope(binding=APP))
        from openskydive.frames import Frame
        frame = Frame(seq=0, timestamp=1.0, width=1, height=1,
                      source="test", owner=APP)
        self.assertTrue(guard.allow(frame, alive))

    def test_foreign_owner_latches_permanently(self):
        alive = FakeProbe(1000)
        guard = FrameGuard(CaptureScope(binding=APP))
        self.assertTrue(guard.allow(APP, alive))
        self.assertFalse(guard.allow(OTHER, alive))
        self.assertEqual(guard.tripped, "frame not from the bound target")
        self.assertEqual(str(guard.tripped), FRAME_NOT_BOUND)
        self.assertEqual(guard.tripped(), FRAME_NOT_BOUND)
        self.assertFalse(guard.allow(APP, alive))
        self.assertEqual(guard.reason, FRAME_NOT_BOUND)
        self.assertTrue(guard.is_tripped)
        # A new explicit guard resets; the old one stays latched.
        fresh = FrameGuard(CaptureScope(binding=APP))
        self.assertTrue(fresh.allow(APP, alive))
        self.assertFalse(guard.allow(APP, alive))

    def test_blocked_foreign_frame_does_not_latch_before_allowed(self):
        alive = FakeProbe(1000)
        guard = FrameGuard(scope=CaptureScope(binding=APP))
        self.assertFalse(guard.allow(None, alive))
        self.assertEqual(str(guard.tripped), FRAME_NOT_BOUND)

    def test_pid_reuse_and_exit_latch(self):
        guard = FrameGuard(CaptureScope(binding=APP))
        self.assertFalse(guard.allow(APP, FakeProbe(2000)))
        self.assertEqual(guard.tripped, "target exited or its pid was reused")
        self.assertEqual(guard.tripped(), TARGET_EXITED)
        self.assertFalse(guard.allow(APP, FakeProbe(1000)))

        guard = FrameGuard(CaptureScope(binding=APP))
        self.assertFalse(guard.allow(APP, FakeProbe(None)))
        self.assertEqual(guard.tripped, TARGET_EXITED)

        guard = FrameGuard(CaptureScope(binding=APP))
        self.assertFalse(guard.allow(APP, None))
        self.assertEqual(guard.tripped, TARGET_EXITED)

    def test_owner_window_id_mismatch(self):
        bound = TargetBinding(pid=42, start_time=1000, window_id=11)
        guard = FrameGuard(CaptureScope(binding=bound))
        other_win = {"pid": 42, "start_time": 1000, "window_id": 12}
        self.assertFalse(guard.allow(other_win, FakeProbe(1000)))
        self.assertEqual(guard.tripped, FRAME_NOT_BOUND)

    def test_error_constants(self):
        self.assertEqual(NO_TARGET_PIXELS, "no target pixels")
        self.assertEqual(PRIVATE_NEEDS_TARGET,
                         "Private mode without a bound target")
        self.assertEqual(WINDOW_OUTSIDE_PLAN, "window outside the plan")
        self.assertEqual(NO_COMPOSITE_OR_DAMAGE, "no Composite or Damage")
        self.assertIn("X Composite and Damage extensions",
                      NO_COMPOSITE_DAMAGE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
