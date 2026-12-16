"""Verified dialog-confirm helpers (F5/F14 live-flow findings).

Native dialogs (e.g. LibreOffice Save) are modal surfaces centered
on screen. Whether one is open can be verified from frames alone:
the center region changes substantially when a modal appears,
while ordinary typing/clicking elsewhere changes little there.
This gives the save sequence a verification gate instead of blind
key chords: open dialog -> verify -> type filename -> mnemonic
confirm -> verify file exists.
"""
from __future__ import annotations


def center_diff_ratio(a, b) -> float:
    """Fraction of sampled center-region pixels that differ between
    two frames (0.0 when pixel data is unavailable or sizes differ)."""
    if a is None or b is None:
        return 0.0
    pa, pb = getattr(a, "pixels", None), getattr(b, "pixels", None)
    w, h = getattr(a, "width", 0), getattr(a, "height", 0)
    if not pa or not pb or not w or not h:
        return 0.0
    if (w, h) != (getattr(b, "width", 0), getattr(b, "height", 0)):
        return 0.0
    x0, x1 = w // 4, (3 * w) // 4
    y0, y1 = h // 4, (3 * h) // 4
    step = max(1, w // 200)
    diff = total = 0
    for yy in range(y0, y1, step):
        base = yy * w * 3
        for xx in range(x0, x1, step):
            i = base + xx * 3
            total += 1
            if pa[i:i + 3] != pb[i:i + 3]:
                diff += 1
    return diff / total if total else 0.0


def dialog_appeared(before, after, threshold: float = 0.05) -> bool:
    """True when the center region changed enough to indicate a
    modal dialog appearing between the two frames."""
    return center_diff_ratio(before, after) > threshold
