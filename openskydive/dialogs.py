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


# Save-button center as a fraction of screen size, measured from
# LibreOffice's native save dialog screenshots (1920x1080: ~1458,955).
SAVE_BUTTON_FRACTION = (1458 / 1920, 955 / 1080)

# LibreOffice File-menu and its Save item, same measured geometry
# (File label ~(21,46), Save item ~(45,356) at 1920x1080).
FILE_MENU_FRACTION = (21 / 1920, 46 / 1080)
SAVE_ITEM_FRACTION = (45 / 1920, 356 / 1080)


def open_save_dialog(grab, act, before, click=None, sleep=None) -> dict:
    """Verified save-dialog opening: Ctrl+S first; if the center-diff
    check shows no dialog (focus-dependent failure observed live),
    fall back to File menu > Save clicks, re-verifying after.
    Returns {opened, via, steps}."""
    import time as _time
    from .actions import Action
    if sleep is None:
        sleep = _time.sleep
    steps: list[str] = []
    act(Action("key", {"keys": ["ctrl", "s"]}))
    steps.append("ctrl+s")
    sleep(2)
    if dialog_appeared(before, grab()):
        return {"opened": True, "via": "ctrl+s", "steps": steps}
    if click is not None:
        frame = grab()
        w = getattr(frame, "width", 0) or 1920
        h = getattr(frame, "height", 0) or 1080
        click(int(w * FILE_MENU_FRACTION[0]), int(h * FILE_MENU_FRACTION[1]))
        steps.append("file-menu-click")
        sleep(1)
        click(int(w * SAVE_ITEM_FRACTION[0]), int(h * SAVE_ITEM_FRACTION[1]))
        steps.append("save-item-click")
        sleep(2)
        if dialog_appeared(before, grab()):
            return {"opened": True, "via": "file-menu", "steps": steps}
    return {"opened": False, "via": None, "steps": steps}


def confirm_save_dialog(grab, act, before, file_exists, click=None,
                        sleep=None) -> dict:
    """Verified dialog-confirm escalation for an OPEN save dialog.

    Tries, in order, checking after each step (file exists OR the
    dialog disappeared vs the pre-dialog frame):
    1. mnemonic Alt+S, 2. Enter, 3. click at SAVE_BUTTON_FRACTION,
    4. Tab+Space cycles. Returns {confirmed, via, steps}."""
    import time as _time
    from .actions import Action
    if sleep is None:
        sleep = _time.sleep
    steps: list[str] = []

    def _done():
        if file_exists():
            return True
        return not dialog_appeared(before, grab())

    for label, keys in (("mnemonic-alt+s", ["alt", "s"]),
                        ("enter", ["Return"])):
        act(Action("key", {"keys": keys}))
        steps.append(label)
        sleep(1)
        if _done():
            return {"confirmed": True, "via": label, "steps": steps}
    if click is not None:
        frame = grab()
        w = getattr(frame, "width", 0) or 1920
        h = getattr(frame, "height", 0) or 1080
        click(int(w * SAVE_BUTTON_FRACTION[0]),
              int(h * SAVE_BUTTON_FRACTION[1]))
        steps.append("save-button-click")
        sleep(1)
        if _done():
            return {"confirmed": True, "via": "save-button-click",
                    "steps": steps}
    for _ in range(12):
        act(Action("key", {"keys": ["Tab"]}))
        act(Action("key", {"keys": ["space"]}))
        steps.append("tab-space")
        sleep(0.3)
        if _done():
            return {"confirmed": True, "via": "tab-space", "steps": steps}
    return {"confirmed": False, "via": None, "steps": steps}
