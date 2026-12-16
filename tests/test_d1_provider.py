import base64
import unittest
from unittest.mock import patch

from openskydive.frames import SyntheticFrameSource
from openskydive.providers import (
    D1OmniProvider, ProviderError, resolve_provider,
)

FRAME = SyntheticFrameSource(320, 200).grab(0)


def fake_transport(reply, capture=None):
    def transport(payload):
        if capture is not None:
            capture.append(payload)
        return reply
    return transport


class TestD1OmniZoom(unittest.TestCase):
    """Two-stage zoom: coarse 3x3 cell, then a cropped sub-grid
    pass inside that cell for finer grounding (~1/9 screen)."""

    def _seq_transport(self, replies, capture):
        calls = {"n": 0}

        def transport(payload):
            capture.append(payload)
            i = min(calls["n"], len(replies) - 1)
            calls["n"] += 1
            return replies[i]

        return transport

    def test_zoom_refines_cell_to_subcell_centre(self):
        capture = []
        replies = [
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.0}, "present": {"noul": 0.9}}},
            {"answers": {"region": {"choice": "middle-center"},
                         "done": {"noul": 0.0}, "present": {"noul": 0.9}}},
        ]
        p = D1OmniProvider(transport=self._seq_transport(replies, capture),
                           zoom=True)
        acts = p.plan("click the icon", FRAME, [])
        self.assertEqual(len(capture), 2)
        # Stage-2 image is a crop of the stage-1 image (smaller).
        import io
        from PIL import Image
        img1 = Image.open(io.BytesIO(base64.b64decode(
            capture[0]["images"][0].split(",", 1)[1])))
        img2 = Image.open(io.BytesIO(base64.b64decode(
            capture[1]["images"][0].split(",", 1)[1])))
        self.assertLess(img2.width, img1.width)
        self.assertLess(img2.height, img1.height)
        # 320x200: top-left cell x0=0 w=106, y0=0 h=66; its
        # middle-center subcell centre = (52, 33).
        self.assertEqual(acts[0].args, {"x": 52, "y": 33})

    def test_zoom_off_by_default_single_call(self):
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.0}}}, capture))
        p.plan("click the icon", FRAME, [])
        self.assertEqual(len(capture), 1)


class TestD1OmniProvider(unittest.TestCase):
    def test_plan_clicks_chosen_cell_centre(self):
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "middle-right"},
                         "done": {"noul": 0.05}}}, capture))
        acts = p.plan("click the Apply button", FRAME, [])
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].kind, "click")
        self.assertEqual(acts[0].source, "d1-omni")
        # 320x200, no downscale: middle-right centre = (266, 99)
        self.assertEqual(acts[0].args, {"x": 266, "y": 99})
        payload = capture[0]
        self.assertIn("Apply button", payload["state"])
        self.assertTrue(payload["images"][0].startswith("data:image/png;base64,"))
        criteria = payload["questions"]["region"]["criteria"]
        self.assertEqual(len(criteria), 9)
        self.assertEqual(criteria["middle-right"], "middle row, right column")
        self.assertEqual(payload["questions"]["region"]["type"], "choice")
        self.assertEqual(payload["questions"]["done"]["type"], "noul")

    def test_probabilities_shape_and_done_gate(self):
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"probabilities": {"top-left": 0.9, "top-center": 0.1}},
                         "done": {"noul": 0.2}}}))
        acts = p.plan("click save", FRAME, [])
        # top-left centre of 320x200 = (53, 33)
        self.assertEqual(acts[0].args, {"x": 53, "y": 33})
        done = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.9}}}))
        self.assertEqual(done.plan("click save", FRAME, []), [])

    def test_absent_present_gate_stops_the_loop(self):
        # Live-measured: `present` detects a consumed/absent target
        # (0.10) far more reliably than the composite `done` (0.21).
        absent = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.2},
                         "present": {"noul": 0.1}}}))
        self.assertEqual(absent.plan("click save", FRAME, []), [])
        visible = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.2},
                         "present": {"noul": 0.9}}}))
        self.assertEqual(len(visible.plan("click save", FRAME, [])), 1)

    def test_garbage_region_falls_back_to_centre(self):
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "nowhere"}, "done": {"noul": 0.0}}}))
        acts = p.plan("click save", FRAME, [])
        self.assertEqual(acts[0].args, {"x": 160, "y": 100})

    def test_downscale_scales_coordinates_back(self):
        big = SyntheticFrameSource(1920, 1080).grab(0)
        p = D1OmniProvider(max_width=640, transport=fake_transport(
            {"answers": {"region": {"choice": "bottom-left"},
                         "done": {"noul": 0.0}}}))
        acts = p.plan("click the start button", big, [])
        # sent 640x360 (step 3): bottom-left centre sent (106, 300) -> (318, 900)
        self.assertEqual(acts[0].args, {"x": 318, "y": 900})

    def test_plan_stream_uses_newest_frame(self):
        capture = []
        small = SyntheticFrameSource(320, 200).grab(0)
        big = SyntheticFrameSource(640, 360).grab(1)
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "center-center"},
                         "done": {"noul": 0.0}}}, capture))
        acts = p.plan_stream("click ok", [small, big], [])
        # centre cell of 640x360 = (320, 180)
        self.assertEqual(acts[0].args, {"x": 320, "y": 180})
        self.assertEqual(len(capture[0]["questions"]["region"]["criteria"]), 9)

    def test_history_is_folded_into_state(self):
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.0}}}, capture))
        p.plan("click save", FRAME, ["click x=10 y=20"])
        self.assertIn("Already done previously: click x=10 y=20", capture[0]["state"])

    def test_conversation_turns_are_not_folded_as_already_done(self):
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.0}}}, capture))
        p.plan("click save", FRAME,
               ["user: click save", "agent: ok", "click x=10 y=20"])
        self.assertIn("Already done previously: click x=10 y=20",
                      capture[0]["state"])
        self.assertNotIn("user: click save", capture[0]["state"])

    def test_plan_from_audio_wraps_wav_and_attaches_frame(self):
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "middle-center"},
                         "done": {"noul": 0.0}}}, capture))
        acts = p.plan_from_audio([b"\x00\x00" * 1600], FRAME, [])
        self.assertEqual(acts[0].kind, "click")
        payload = capture[0]
        self.assertIn("spoken instruction", payload["state"])
        b64 = payload["files"][0].split(",", 1)[1]
        self.assertEqual(base64.b64decode(b64)[:4], b"RIFF")

    def test_plan_from_audio_region_question_references_spoken_instruction(self):
        # The region question must point at the audio itself; with an
        # empty instruction text interpolated the model has nothing
        # to ground the choice on (live realtime-audio requirement).
        capture = []
        p = D1OmniProvider(transport=fake_transport(
            {"answers": {"region": {"choice": "top-left"},
                         "done": {"noul": 0.0}}}, capture))
        p.plan_from_audio([b"\x00\x00" * 1600], FRAME, [])
        q = capture[0]["questions"]["region"]["instructions"]
        self.assertIn("spoken instruction", q)
        self.assertIn("attached audio", q)

    def test_unreachable_server_is_a_clear_provider_error(self):
        p = D1OmniProvider(url="http://127.0.0.1:9/v1/systemone", timeout=1)
        with patch("urllib.request.urlopen", side_effect=OSError("refused")):
            with self.assertRaises(ProviderError) as cm:
                p.plan("click save", FRAME, [])
        self.assertIn("docs/D1-OMNI.md", str(cm.exception))

    def test_resolve_provider_registers_d1_omni(self):
        provider, notice = resolve_provider("d1-omni")
        self.assertIsInstance(provider, D1OmniProvider)
        self.assertIn("d1-omni", notice)


if __name__ == "__main__":
    unittest.main()
