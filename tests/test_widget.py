"""FloatingStatusWidget tests — fake-Tk harness (no display needed).

Follows the fake-Tk patterns in tests/test_gui.py: widget classes
record geometry/bindings/canvas items instead of touching a real
display, so top-center placement, bar animation, and dragging are
assertable headless. Real-Tk coverage lives in the gated live tests
(tests/test_live_x11.py).
"""
import re
import unittest
from types import SimpleNamespace

from openskydive.widget import (
    BAR_COUNT,
    TOP_PAD,
    WIDGET_HEIGHT,
    FloatingStatusWidget,
    bar_heights,
    dot_color,
    top_center_origin,
    width_for_text,
)


def _parse_geometry(g):
    m = re.match(r"(\d+)x(\d+)(?:\+(-?\d+)\+(-?\d+))?", g or "")
    if not m:
        return (0, 0, 0, 0)
    w, h, x, y = m.groups()
    return (int(w), int(h), int(x or 0), int(y or 0))


class FakeCanvas:
    def __init__(self, parent, width=None, height=None, bg=None, **kw):
        self.parent = parent
        self.width, self.height, self.bg = width, height, bg
        self.kw = kw
        self.items = {}   # id -> [kind, coords list, kwargs]
        self._next = 0
        self.handlers = {}
        self.configs = []

    def _add(self, kind, coords, kw):
        self._next += 1
        self.items[self._next] = [kind, list(coords), dict(kw)]
        return self._next

    def create_rectangle(self, *c, **kw):
        return self._add("rectangle", c, kw)

    def create_oval(self, *c, **kw):
        return self._add("oval", c, kw)

    def create_text(self, *c, **kw):
        return self._add("text", c, kw)

    def create_polygon(self, *c, **kw):
        return self._add("polygon", c, kw)

    def coords(self, item, *new):
        if new:
            self.items[item][1] = list(new)
        return list(self.items[item][1])

    def itemconfig(self, item, **kw):
        self.items[item][2].update(kw)

    itemconfigure = itemconfig

    def delete(self, *tags):
        doomed = [i for i, (kind, coords, kw) in self.items.items()
                  if i in tags or kw.get("tags") in tags]
        for i in doomed:
            del self.items[i]

    def config(self, **kw):
        self.configs.append(kw)
        if "width" in kw:
            self.width = kw["width"]
        if "height" in kw:
            self.height = kw["height"]
        if "bg" in kw:
            self.bg = kw["bg"]

    configure = config

    def pack(self, **kw):
        pass

    def place(self, **kw):
        pass

    def bind(self, seq, fn):
        self.handlers[seq] = fn


class FakeWindow:
    """Tk root / Toplevel stand-in recording geometry and attrs."""

    def __init__(self, parent=None, **kw):
        self.parent = parent
        self._geometry = ""
        self.attrs = {}
        self.overridden = None
        self.destroyed = False
        self.lifted = False
        self.handlers = {}
        self.configs = []
        # Screen size inherits from the parent chain (a Toplevel reads
        # the display of its root).
        self.screen_w = getattr(parent, "screen_w", 1920)
        self.screen_h = getattr(parent, "screen_h", 1080)

    def overrideredirect(self, v=None):
        self.overridden = v
        return v

    def attributes(self, name=None, value=None):
        if name is None:
            return self.attrs
        if value is None:
            return self.attrs.get(name)
        self.attrs[name] = value

    def geometry(self, g=None):
        if g is None:
            return self._geometry
        self._geometry = g

    def winfo_screenwidth(self):
        return self.screen_w

    def winfo_screenheight(self):
        return self.screen_h

    def winfo_rootx(self):
        return _parse_geometry(self._geometry)[2]

    def winfo_rooty(self):
        return _parse_geometry(self._geometry)[3]

    def winfo_width(self):
        return _parse_geometry(self._geometry)[0]

    def winfo_height(self):
        return _parse_geometry(self._geometry)[1]

    def destroy(self):
        self.destroyed = True

    def lift(self):
        self.lifted = True

    def bind(self, seq, fn):
        self.handlers[seq] = fn

    def config(self, **kw):
        self.configs.append(kw)

    configure = config

    def update_idletasks(self):
        pass

    def update(self):
        pass

    def title(self, t=None):
        self._title = t


def make_fake_tk(screen_w=1920, screen_h=1080):
    root = FakeWindow()
    root.screen_w, root.screen_h = screen_w, screen_h
    tk = SimpleNamespace(Toplevel=FakeWindow, Canvas=FakeCanvas, Tk=FakeWindow)
    return tk, root


def _bar_heights(widget):
    out = []
    for item in widget._bar_items:
        c = widget.canvas.coords(item)
        out.append(c[3] - c[1])
    return out


class TestWidgetGeometry(unittest.TestCase):
    def test_created_top_center_with_pad_below_top_edge(self):
        tk, root = make_fake_tk(1920, 1080)
        w = FloatingStatusWidget(root, tk=tk)
        self.assertTrue(w.top.overridden)          # overrideredirect(True)
        self.assertTrue(w.top.attrs.get("-topmost"))  # always on top
        width, height, x, y = _parse_geometry(w.top.geometry())
        self.assertEqual(height, WIDGET_HEIGHT)
        self.assertEqual(y, TOP_PAD)               # ≈14px below top, not flush
        self.assertEqual(y, 14)
        self.assertEqual(x, (1920 - width) // 2)   # centered horizontally
        self.assertEqual(width, w.width)

    def test_top_center_origin_clamps_on_narrow_screen(self):
        self.assertEqual(top_center_origin(1920, 200), (860, 14))
        self.assertEqual(top_center_origin(150, 200), (0, 14))  # never negative

    def test_width_grows_with_text_and_clamps(self):
        self.assertGreater(width_for_text("x" * 30), width_for_text("Ready"))
        self.assertLessEqual(width_for_text("x" * 500), 380)
        self.assertGreaterEqual(width_for_text(""), 200)

    def test_long_status_recenters_when_not_dragged(self):
        tk, root = make_fake_tk(1920, 1080)
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("● Done (12 executed)", busy=False)
        width, height, x, y = _parse_geometry(w.top.geometry())
        self.assertEqual(width, w.width)
        self.assertEqual(x, (1920 - width) // 2)
        self.assertEqual(y, 14)


class TestWidgetBars(unittest.TestCase):
    def test_idle_is_calm_with_green_dot(self):
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("● Ready")
        w.tick()
        self.assertEqual(_bar_heights(w), [2] * BAR_COUNT)
        dot_fill = w.canvas.items[w._dot][2].get("fill")
        self.assertEqual(dot_fill, "#34D399")  # green idle
        self.assertEqual(dot_color("● Ready", False, None), "#34D399")

    def test_busy_bars_bounce_and_dot_turns_amber(self):
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("● Running…", busy=True)
        self.assertEqual(dot_color("● Running…", True, None), "#FBBF24")
        w.tick()
        first = _bar_heights(w)
        self.assertTrue(any(h > 2 for h in first))
        w.tick()
        w.tick()
        later = _bar_heights(w)
        self.assertNotEqual(first, later)  # phase-advanced bounce

    def test_listening_level_scales_bars(self):
        quiet = bar_heights(3, level=0.1)
        loud = bar_heights(3, level=0.95)
        self.assertLess(max(quiet), max(loud))
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("Listening", level=0.9)
        w.tick()
        self.assertTrue(any(h > 2 for h in _bar_heights(w)))
        self.assertEqual(w.canvas.items[w._dot][2].get("fill"), "#FBBF24")

    def test_listening_zero_level_uses_idle_floor(self):
        # Persistent listening with level 0.0 (between audio steps)
        # must still animate: effective level floors at ~0.15.
        for phase in range(10):
            self.assertEqual(bar_heights(phase, level=0.0),
                             bar_heights(phase, level=0.15),
                             f"phase {phase}")
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("Listening", level=0.0)
        for _ in range(8):
            w.tick()
            self.assertTrue(any(h > 2 for h in _bar_heights(w)))
        self.assertEqual(w.level, 0.0)  # stored level untouched by floor

    def test_set_status_updates_text_item(self):
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.set_status("hello widget")
        self.assertEqual(w.text, "hello widget")
        self.assertEqual(w.canvas.items[w._text_item][2].get("text"),
                         "hello widget")

    def test_error_text_dot_is_red(self):
        self.assertEqual(dot_color("error: boom", False, None), "#F87171")


class TestWidgetDrag(unittest.TestCase):
    def test_drag_handlers_bound_on_canvas(self):
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        self.assertIn("<ButtonPress-1>", w.canvas.handlers)
        self.assertIn("<B1-Motion>", w.canvas.handlers)

    def test_drag_moves_window_and_disables_recentering(self):
        tk, root = make_fake_tk(1920, 1080)
        w = FloatingStatusWidget(root, tk=tk)
        _, _, x0, y0 = _parse_geometry(w.top.geometry())
        press = w.canvas.handlers["<ButtonPress-1>"]
        motion = w.canvas.handlers["<B1-Motion>"]
        press(SimpleNamespace(x_root=x0 + 40, y_root=y0 + 16, x=40, y=16))
        motion(SimpleNamespace(x_root=x0 + 140, y_root=y0 + 116, x=140, y=116))
        _, _, x1, y1 = _parse_geometry(w.top.geometry())
        self.assertEqual((x1, y1), (x0 + 100, y0 + 100))
        self.assertTrue(w.user_moved)
        # After a user drag, a longer status must NOT snap back to
        # top-center: x stays where the user put it.
        w.set_status("● Done (12 executed)", busy=False)
        _, _, x2, y2 = _parse_geometry(w.top.geometry())
        self.assertEqual((x2, y2), (x1, y1))
        w.show()
        _, _, x3, y3 = _parse_geometry(w.top.geometry())
        self.assertEqual((x3, y3), (x1, y1))


class TestWidgetClose(unittest.TestCase):
    def test_close_destroys_and_is_idempotent(self):
        tk, root = make_fake_tk()
        w = FloatingStatusWidget(root, tk=tk)
        w.close()
        self.assertTrue(w.top.destroyed)
        w.close()  # no raise
        phase = w.phase
        w.tick()   # no-op after close, never crashes a poll loop
        w.set_status("still here?")
        self.assertEqual(w.phase, phase)


if __name__ == "__main__":
    unittest.main()
