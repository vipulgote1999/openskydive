import unittest
from types import SimpleNamespace

from openskydive.actions import Action
from openskydive.guidance_overlay import (
    CARD_MAX_WIDTH, DEFAULT_FONT_SIZE, MAX_TEXT_CHARS, layout_guidance_card,
    place_guidance_card, render_guidance_rgba, wrap_guidance_text,
    _load_font,
)


class TestGuidanceLayout(unittest.TestCase):
    def test_wrap_respects_pixel_width_and_long_text(self):
        font = _load_font(18)
        lines = wrap_guidance_text(
            "1. Quick Selection (W) is highlighted in the left toolbar. "
            "Pick it and drag over the branch to mask it carefully.",
            font, 260)
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(font.getlength(line), 260.5)
        wrapped = wrap_guidance_text("x" * (MAX_TEXT_CHARS + 40), font, 500)
        self.assertTrue(wrapped[-1].endswith("…"))

    def test_font_size_changes_card_height(self):
        small = layout_guidance_card("Tell me how to mask the branch",
                                     font_size=14)
        large = layout_guidance_card("Tell me how to mask the branch",
                                     font_size=28)
        self.assertGreater(large.height, small.height)
        self.assertGreater(large.width, small.width)
        self.assertLessEqual(large.width, CARD_MAX_WIDTH)
        self.assertEqual(small.font_size, 14)

    def test_card_position_clamped_and_centered_default(self):
        self.assertEqual(place_guidance_card(300, 100, 1920, 1080), (810, 108))
        x, y = place_guidance_card(300, 100, 1920, 1080, x=99999, y=99999)
        self.assertLessEqual(x + 300, 1920 - 8)
        self.assertLessEqual(y + 100, 1080 - 8)
        self.assertEqual(place_guidance_card(300, 100, 1920, 1080, x=-50,
                                             y=-50), (8, 8))

    def test_render_card_and_annotation_alpha(self):
        img, layout = render_guidance_rgba(
            800, 500,
            text="Click the Quick Selection tool in the left toolbar.",
            x=120, y=80, font_size=20,
            annotations=[(500, 300, 30, "Select")])
        self.assertEqual(img.mode, "RGBA")
        self.assertEqual(img.size, (800, 500))
        self.assertIsNotNone(layout)
        # Card area has opaque-ish pixels; transparent corner stays clear.
        self.assertEqual(img.getpixel((5, 5))[3], 0)
        cx, cy, w, h = layout
        card_px = img.getpixel((cx + w // 2, cy + h // 2))
        self.assertGreater(card_px[3], 200)
        # Annotation ring is painted around (500, 300).
        ring_px = img.getpixel((500, 270))
        self.assertGreater(ring_px[3], 200)
        # Empty surface is fully transparent.
        empty, lay = render_guidance_rgba(320, 200, text="   ")
        self.assertIsNone(lay)
        self.assertEqual(empty.getextrema()[3], (0, 0))

    def test_style_colours_apply(self):
        img, layout = render_guidance_rgba(
            500, 300, text="Step", bg="#000000", fg="#ffffff",
            font_size=DEFAULT_FONT_SIZE)
        cx, cy, w, h = layout
        px = img.getpixel((cx + 6, cy + 6))
        self.assertLess(px[0], 40)
        self.assertLess(px[1], 40)
        self.assertLess(px[2], 40)


class TestGuidanceDispatch(unittest.TestCase):
    def test_session_dispatches_text_position_font_and_annotations(self):
        from openskydive.session import AgentSession
        called = []
        class Guidance:
            def show_text(self, text, **kw):
                called.append(("text", text, kw))
            def annotate(self, x, y, r, label):
                called.append(("annotate", x, y, r, label))
        class Overlay:
            def show_text(self, text):
                raise AssertionError("must route to guidance overlay")
            def annotate(self, *a):
                raise AssertionError("must route to guidance overlay")
        fake = SimpleNamespace(overlay=Overlay(), guidance_overlay=Guidance())
        AgentSession._dispatch_overlay(fake, SimpleNamespace(events=[]),
                                       Action("overlay_text", {
                                           "text": "1. Click Quick Selection",
                                           "x": 640, "y": 180,
                                           "font_size": 24, "timeout": 8}))
        AgentSession._dispatch_overlay(fake, SimpleNamespace(events=[]),
                                       Action("annotate", {
                                           "x": 40, "y": 200, "radius": 20,
                                           "label": "Quick Selection"}))
        self.assertEqual(called[0][0], "text")
        self.assertEqual(called[0][2],
                         {"x": 640, "y": 180, "font_size": 24, "timeout": 8})
        self.assertEqual(called[1], ("annotate", 40, 200, 20,
                                     "Quick Selection"))

    def test_action_validation_for_guidance_fields(self):
        a = Action("overlay_text", {"text": "step", "x": 10, "y": 20,
                                    "font_size": 22, "timeout": 5})
        self.assertEqual(a.args["font_size"], 22)
        with self.assertRaises(ValueError):
            Action("overlay_text", {"text": "step", "font_size": 500})
        with self.assertRaises(ValueError):
            Action("overlay_text", {"text": "step", "timeout": -1})
        with self.assertRaises(TypeError):
            Action("overlay_style", {"font_size": "large"})


if __name__ == "__main__":
    unittest.main()
