import os
import unittest
from unittest.mock import patch

from openskydive.frames import BackendUnavailable, resolve_frame_source
from openskydive.portal import (
    PortalFrameSource, extract_session_handle, extract_stream_info,
    extract_stream_node, gst_capture_argv, select_sources_opts,
)


class TestPortalCaptureGating(unittest.TestCase):
    def test_requires_wayland_display(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                PortalFrameSource()

    def test_missing_tools_raise_clearly(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": d, "WAYLAND_DISPLAY": "wayland-test"}
            with patch.dict(os.environ, env):
                with self.assertRaises(BackendUnavailable):
                    PortalFrameSource()

    def test_resolve_portal_without_display_raises(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(BackendUnavailable):
                resolve_frame_source("portal")

    def test_extract_stream_node_and_argv(self):
        out = ("(uint32 0, {'streams': <[(uint32 31, "
               "{'position': <(0, 0)>, 'size': <(1280, 720)>, "
               "'source_type': <uint32 1>})]>, 'persist_mode': <uint32 0>})")
        self.assertEqual(extract_stream_node(out), 31)
        self.assertIsNone(extract_stream_node("(uint32 1, @a{sv} {})"))
        argv = gst_capture_argv(31, "/tmp/frame.png", timeout=9)
        self.assertIn("pipewiresrc", argv)
        self.assertIn("path=31", argv)
        self.assertIn("pngenc", argv)
        self.assertIn("location=/tmp/frame.png", argv)
        self.assertEqual(argv[:4], ["timeout", "-s", "INT", "9"])


    def test_extract_png_frames_stream_splitter(self):
        from openskydive.frames import encode_png
        from openskydive.portal import _extract_png_frames
        p1 = encode_png(2, 1, bytes([255, 0, 0, 0, 255, 0]))
        p2 = encode_png(1, 1, bytes([0, 0, 255]))
        buf = bytearray(p1 + p2 + p1[:10])
        frames = _extract_png_frames(buf)
        self.assertEqual(frames, [p1, p2])
        self.assertEqual(bytes(buf), p1[:10])

    def test_extract_stream_info_window_screen_and_missing(self):
        screen = ("(uint32 0, {'streams': <[(uint32 31, "
                  "{'position': <(0, 0)>, 'size': <(1280, 720)>, "
                  "'source_type': <uint32 1>})]>, 'persist_mode': <uint32 0>})")
        window = ("(uint32 0, {'streams': <[(uint32 41, "
                  "{'size': <(800, 600)>, 'source_type': <uint32 2>})]>})")
        info = extract_stream_info(screen)
        self.assertEqual((info.node_id, info.source_type), (31, 1))
        self.assertEqual(info, (31, 1))
        self.assertEqual(info.node, 31)
        self.assertEqual(extract_stream_info(window).source_type, 2)
        self.assertEqual(extract_stream_info(window).node_id, 41)
        missing = extract_stream_info(
            "(uint32 0, {'streams': <[(uint32 7, {'position': <(0, 0)>})]>})")
        self.assertEqual(missing, (7, None))
        self.assertEqual(extract_stream_info("(uint32 1, @a{sv} {})"),
                         (None, None))
        self.assertEqual(extract_stream_info(""),
                         (None, None))

    def test_select_sources_options_private_vs_public(self):
        self.assertIn("<uint32 2>", select_sources_opts(True))
        self.assertNotIn("<uint32 3>", select_sources_opts(True))
        self.assertIn("<uint32 3>", select_sources_opts(False))
        self.assertEqual(select_sources_opts(False),
                         "@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
                         "'cursor-mode': <uint32 2>}")

    def test_extract_session_handle_variants(self):
        self.assertEqual(
            extract_session_handle(
                "(uint32 0, {'session_handle': <objectpath "
                "'/org/freedesktop/portal/desktop/session/1_2/tok'>})"),
            "/org/freedesktop/portal/desktop/session/1_2/tok")
        self.assertIsNone(extract_session_handle("(uint32 0, @a{sv} {})"))
        self.assertIsNone(extract_session_handle(
            "(uint32 0, {'session_handle': <''>})"))

    def _make_private_source(self, target=None, private=True, **patch_kwargs):
        from unittest.mock import patch
        ctx = [
            patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-test"},
                       clear=True),
            patch("openskydive.portal.shutil.which", return_value="/bin/true"),
            patch("openskydive.portal._pipewire_plugin_available",
                  return_value=(True, "")),
        ]
        self.addCleanup(ctx[0].stop); ctx[0].start()
        self.addCleanup(ctx[1].stop); ctx[1].start()
        self.addCleanup(ctx[2].stop); ctx[2].start()
        return PortalFrameSource(private=private, target=target)

    def _run_session(self, src, start_out, create_out=None, fail_create=False):
        calls = []

        def fake_call(self, method, *args, timeout=25):
            calls.append((method, args))
            if method == "CreateSession":
                if fail_create:
                    return create_out, 0
                return (create_out if create_out is not None
                        else "(uint32 0, @a{sv} {})"), 0
            if method == "SelectSources":
                return "(uint32 0, @a{sv} {})", 0
            if method == "Start":
                return start_out, 0
            return "", 1

        from unittest.mock import patch
        with patch.object(PortalFrameSource, "_call", new=fake_call):
            node = src._ensure_session()
        return node, calls

    def test_private_session_selects_window_only_and_accepts_window(self):
        from openskydive.privacy import TargetBinding
        binding = TargetBinding(pid=42, start_time=100)
        src = self._make_private_source(target=binding)
        self.assertTrue(src.private)
        self.assertEqual(src.binding, binding)
        start = ("(uint32 0, {'streams': <[(uint32 51, "
                 "{'size': <(640, 480)>, 'source_type': <uint32 2>})]>})")
        node, calls = self._run_session(src, start)
        self.assertEqual(node, 51)
        self.assertEqual(src._node_id, 51)
        self.assertEqual(src.source_type, 2)
        select = [c for c in calls if c[0] == "SelectSources"][0]
        self.assertIn("<uint32 2>", select[1][-1])
        src.close()

    def test_private_session_rejects_whole_screen_stream(self):
        src = self._make_private_source()
        start = ("(uint32 0, {'streams': <[(uint32 31, "
                 "{'size': <(1280, 720)>, 'source_type': <uint32 1>})]>})")
        with self.assertRaises(BackendUnavailable) as ctx:
            self._run_session(src, start)
        self.assertEqual(
            str(ctx.exception),
            "Private mode needs a window, and a whole screen was picked")
        self.assertIsNone(src._node_id)

    def test_non_private_session_still_accepts_screen_stream(self):
        src = self._make_private_source(private=False)
        start = ("(uint32 0, {'streams': <[(uint32 31, "
                 "{'size': <(1280, 720)>, 'source_type': <uint32 1>})]>})")
        node, calls = self._run_session(src, start)
        self.assertEqual(node, 31)
        select = [c for c in calls if c[0] == "SelectSources"][0]
        self.assertIn("<uint32 3>", select[1][-1])
        src.close()

    def test_start_without_stream_and_missing_session_handle_errors(self):
        src = self._make_private_source()
        with self.assertRaises(BackendUnavailable) as ctx:
            self._run_session(src, "(uint32 0, @a{sv} {})")
        self.assertEqual(str(ctx.exception), "the portal started no stream")

        with self.assertRaises(BackendUnavailable) as ctx:
            self._run_session(src, "(uint32 0, @a{sv} {})",
                              create_out="(uint32 0, {'other': <1>})")
        self.assertEqual(str(ctx.exception), "no session handle")

        with self.assertRaises(BackendUnavailable) as ctx:
            self._run_session(
                src, "(uint32 0, @a{sv} {})",
                create_out="(uint32 0, {'session_handle': <''>})")
        self.assertEqual(str(ctx.exception), "no session handle")

    def test_reported_session_handle_is_used_for_select_and_start(self):
        src = self._make_private_source()
        start = ("(uint32 0, {'streams': <[(uint32 9, "
                 "{'source_type': <uint32 2>})]>})")
        handle = "/org/freedesktop/portal/desktop/session/1_2/custom"
        create = ("(uint32 0, {'session_handle': <objectpath '%s'>})"
                  % handle)
        node, calls = self._run_session(src, start, create_out=create)
        self.assertEqual(node, 9)
        select = [c for c in calls if c[0] == "SelectSources"][0]
        start_call = [c for c in calls if c[0] == "Start"][0]
        self.assertEqual(select[1][1], handle)
        self.assertEqual(start_call[1][1], handle)

    def test_missing_pipewire_plugin_is_feature_gated_with_hint(self):
        from unittest.mock import patch
        with patch("openskydive.portal.shutil.which", return_value=None), \
                patch.dict(os.environ,
                           {"OPENSKYDIVE_GST_PLUGIN_PATH": "/nonexistent/plugins"},
                           clear=False):
            ok, message = __import__(
                "openskydive.portal", fromlist=["_pipewire_plugin_available"]
            )._pipewire_plugin_available()
        self.assertFalse(ok)
        self.assertIn("OPENSKYDIVE_GST_PLUGIN_PATH", message)
        self.assertIn("pipewiresrc", message)

        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-test"},
                        clear=True), \
                patch("openskydive.portal.shutil.which",
                      return_value="/bin/true"), \
                patch("openskydive.portal._pipewire_plugin_available",
                      return_value=(False, "pipewiresrc missing; set "
                                           "OPENSKYDIVE_GST_PLUGIN_PATH")):
            with self.assertRaises(BackendUnavailable) as ctx:
                PortalFrameSource(private=True)
            self.assertIn("OPENSKYDIVE_GST_PLUGIN_PATH", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
