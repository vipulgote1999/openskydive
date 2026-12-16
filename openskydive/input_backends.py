"""Linux input injection (Skydive parity F4/F8).

Backends: synthetic (headless), X11 (``xdotool``), Wayland (``ydotool`` /
``wtype`` where the compositor permits). Patterns adopted from the
evaluated `saadkamal/opensky` prior art (see docs/UPSTREAM.md), written
independently here:

- argv-only subprocess execution — prompt text is never interpolated
  into a shell;
- typed text goes via stdin where the tool supports it;
- coordinates are validated ints (see actions.Action);
- Wayland never silently falls through to X11 input.
"""
from __future__ import annotations

import json

import os
import shutil
import re
import subprocess
import time

from .actions import Action
from .frames import BackendUnavailable


def _run(argv: list[str], stdin_text: str | None = None,
         timeout: float = 10) -> None:
    try:
        if stdin_text is None:
            subprocess.run(argv, text=True, check=True, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        else:
            subprocess.run(argv, input=stdin_text, text=True, check=True,
                           capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise BackendUnavailable(f"required tool not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackendUnavailable(
            f"{argv[0]} timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        raise BackendUnavailable(
            f"{argv[0]} failed ({exc.returncode}): {(exc.stderr or '').strip()[:200]}"
        ) from exc


_APP_ID_MAP = {
    "google chrome": "google-chrome", "chrome": "google-chrome",
    "chromium": "chromium", "chromium browser": "chromium",
    "libreoffice calc": "libreoffice-calc",
    "libreoffice writer": "libreoffice-writer",
    "libreoffice impress": "libreoffice-impress",
    "visual studio code": "code", "vscode": "code",
    # Live models ask for the app by binary/display name; gtk-launch
    # needs the reverse-DNS desktop id (observed on Ubuntu 24.04:
    # "open_app xed" failed while org.x.editor launches).
    "xed": "org.x.editor", "text editor": "org.x.editor",
    "calculator": "org.gnome.Calculator",
    "gnome calculator": "org.gnome.Calculator",
}


def _app_candidates(app) -> list[str]:
    """gtk-launch desktop-id candidates for a model-supplied app name:
    known display-name mapping first, then the raw name, then a
    lower-hyphenated normalization (live models say e.g.
    "Google Chrome"/"LibreOffice Calc", gtk-launch wants ids)."""
    raw = str(app).strip()
    base = raw[:-8] if raw.lower().endswith(".desktop") else raw
    mapped = _APP_ID_MAP.get(base.lower())
    norm = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    out = []
    for cand in (mapped, base, norm):
        if cand and cand not in out:
            out.append(cand)
    return out or [raw]


def _gtk_launch(app) -> None:
    """Launch via gtk-launch, trying each candidate desktop id."""
    if not shutil.which("gtk-launch"):
        raise BackendUnavailable("gtk-launch not found; cannot launch apps.")
    candidates = _app_candidates(app)
    errors = []
    for cand in candidates:
        try:
            # Cold starts (LibreOffice first launch) exceed the usual
            # 10 s tool timeout; launching is allowed longer. A launch
            # timeout means the app process spawned but is still
            # starting (gtk-launch waits on it) — treat as started and
            # let the caller's focus poll wait for its window.
            _run(["gtk-launch", cand], timeout=30)
            return
        except BackendUnavailable as exc:
            if "timed out" in str(exc):
                return
            errors.append(str(exc))
    raise BackendUnavailable(
        f"gtk-launch: no such application {app!r} (tried {candidates})")


_KEY_ALIASES = {
    "tab": "Tab", "enter": "Return", "return": "Return",
    "escape": "Escape", "esc": "Escape", "home": "Home", "end": "End",
    "pageup": "Prior", "pagedown": "Next", "space": "space",
    "backspace": "BackSpace", "delete": "Delete",
    "left": "Left", "right": "Right", "up": "Up", "down": "Down",
}


def _normalize_key(name) -> str:
    """Canonical X11 keysym for a model-supplied key name: known
    names map case-insensitively (TAB->Tab, ENTER->Return — the
    uppercase forms silently no-op in xdotool and mangled live
    spreadsheet entry); F-keys uppercased; single chars pass through."""
    s = str(name)
    low = s.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if len(low) == 2 and low[0] == "f" and low[1].isdigit():
        return low.upper()
    return s


class SyntheticInputBackend:
    """Simulated desktop: records actions, tracks a pointer, can be 'taken over'."""

    name = "synthetic"

    def __init__(self, width: int = 320, height: int = 200, windows=None):
        self.width, self.height = width, height
        self.pointer = (width // 2, height // 2)
        self.executed: list[Action] = []
        self.user_moved = False
        # Optional fake-window fixture for tests: list of {"id","title"}
        # dicts (or plain title strings). Empty by default.
        self.windows = list(windows or [])

    def _record(self, action: Action) -> None:
        self.executed.append(action)
        if action.kind in ("move", "click", "double_click", "right_click", "drag"):
            if "x" in action.args and "y" in action.args:
                self.pointer = (action.args["x"], action.args["y"])

    def move(self, x, y): self._record(Action("move", {"x": x, "y": y}, self.name))
    def click(self, x, y): self._record(Action("click", {"x": x, "y": y}, self.name))
    def double_click(self, x, y): self._record(Action("double_click", {"x": x, "y": y}, self.name))
    def right_click(self, x, y): self._record(Action("right_click", {"x": x, "y": y}, self.name))
    def drag(self, x1, y1, x2, y2): self._record(Action("drag", {"x": x2, "y": y2}, self.name))
    def scroll(self, direction, amount=3, x=None, y=None):
        self._record(Action("scroll", {"direction": direction, "amount": amount}, self.name))
    def type_text(self, text): self._record(Action("type", {"text": text}, self.name))
    def press_key(self, keys): self._record(Action("key", {"keys": list(keys)}, self.name))
    def open_app(self, app): self._record(Action("open_app", {"app": app}, self.name))
    def send_message(self, text):
        self._record(Action("send_message", {"text": text}, self.name))
    def delete_file(self, target):
        # Synthetic only: records intent, touches nothing on disk.
        self._record(Action("delete_file", {"target": target}, self.name))
    def activate_window(self, title):
        self._record(Action("activate_window", {"title": str(title)}, self.name))

    def list_windows(self):
        out = []
        for w in self.windows:
            if isinstance(w, dict):
                out.append({"id": str(w.get("id", "")),
                            "title": str(w.get("title", ""))})
            else:
                out.append({"id": str(w), "title": str(w)})
        return out

    def get_pointer(self):
        return self.pointer

    def simulate_user_move(self, x: int, y: int) -> None:
        """Test/demo hook: the human grabs the mouse."""
        self.pointer = (x, y)
        self.user_moved = True


class X11InputBackend:
    name = "x11"

    def __init__(self):
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable("X11 input requires DISPLAY to be set.")
        if not shutil.which("xdotool"):
            raise BackendUnavailable(
                "xdotool not found — install it for X11 input, or use "
                "--display-backend synthetic.")

    # Window we believe should receive keyboard input (set by launch
    # focus / tracked after pointer clicks); type/key re-activate it
    # when another window came front mid-task (live focus drift).
    _expected_window = None

    def _active_window_id(self):
        try:
            r = subprocess.run(["xdotool", "getactivewindow"],
                               capture_output=True, text=True, timeout=10,
                               stdin=subprocess.DEVNULL, check=True)
            return r.stdout.strip() or None
        except Exception:
            return None

    def _ensure_focus(self) -> None:
        exp = getattr(self, "_expected_window", None)
        if not exp:
            return
        try:
            active = self._active_window_id()
        except Exception:
            active = None
        if active is not None and str(active) != str(exp):
            self._activate_window(exp)

    def _track_focus(self) -> None:
        try:
            active = self._active_window_id()
        except Exception:
            active = None
        if active:
            self._expected_window = active

    def move(self, x, y): _run(["xdotool", "mousemove", str(x), str(y)])
    def click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "1"])
        self._track_focus()
    def double_click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", "2", "1"])
        self._track_focus()
    def right_click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "3"])
        self._track_focus()
    def drag(self, x1, y1, x2, y2):
        # Stream intermediate motions with settle delays (live-proven
        # under Xvfb+openbox): a single jump in one xdotool invocation
        # does not engage the WM titlebar drag grab.
        # OPENSKYDIVE_X11_DRAG_ALT=1 holds Alt during the drag for WMs
        # without a titlebar Move binding (Alt+client drag moves the
        # window); off by default to preserve in-app drag semantics.
        alt = os.environ.get("OPENSKYDIVE_X11_DRAG_ALT") == "1"
        _run(["xdotool", "mousemove", str(x1), str(y1)])
        time.sleep(0.3)
        if alt:
            _run(["xdotool", "keydown", "alt"])
        _run(["xdotool", "mousedown", "1"])
        time.sleep(0.1)
        steps = max(1, max(abs(x2 - x1), abs(y2 - y1)) // 20)
        for i in range(1, steps + 1):
            _run(["xdotool", "mousemove",
                  str(x1 + (x2 - x1) * i // steps),
                  str(y1 + (y2 - y1) * i // steps)])
            time.sleep(0.05)
        time.sleep(0.3)
        _run(["xdotool", "mouseup", "1"])
        if alt:
            _run(["xdotool", "keyup", "alt"])
        self._track_focus()
    def scroll(self, direction, amount=3, x=None, y=None):
        btn = "4" if direction == "up" else "5"
        _run(["xdotool", "click", "--repeat", str(int(amount)), btn])
        self._track_focus()
    def type_text(self, text):
        self._ensure_focus()
        _run(["xdotool", "type", "--clearmodifiers", "--", text])
    def press_key(self, keys):
        self._ensure_focus()
        _run(["xdotool", "key", "+".join(_normalize_key(k) for k in keys)])
    def _visible_window_ids(self) -> list[str]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "."],
                               capture_output=True, text=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return []
            return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            return []

    def _activate_window(self, win_id) -> None:
        for argv in (["xdotool", "windowactivate", "--sync", str(win_id)],
                     ["xdotool", "windowraise", str(win_id)]):
            try:
                subprocess.run(argv, capture_output=True, text=True,
                               timeout=10, stdin=subprocess.DEVNULL,
                               check=True)
            except Exception:
                pass

    def list_windows(self) -> list[dict]:
        """Visible windows as {"id", "title"} dicts (stable X11 ids,
        better handles than titles alone). Per-window getwindowname
        failures (window closed mid-enumeration, untitled windows)
        skip that entry — never raise."""
        try:
            r = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", ".*"],
                capture_output=True, text=True, timeout=10,
                stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return []
            ids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            return []
        out = []
        for wid in ids:
            try:
                nr = subprocess.run(
                    ["xdotool", "getwindowname", str(wid)],
                    capture_output=True, text=True, timeout=10,
                    stdin=subprocess.DEVNULL)
                title = nr.stdout.strip() if nr.returncode == 0 else ""
            except Exception:
                continue
            if title:
                out.append({"id": str(wid), "title": title})
        return out

    def activate_window(self, title):
        """Fuzzy title match: first visible window whose title
        contains `title` (case-insensitive substring) is activated
        and remembered as the expected (keyboard-focus) window."""
        needle = str(title or "").strip().lower()
        if not needle:
            raise BackendUnavailable("activate_window needs a window title.")
        for w in self.list_windows():
            if needle in w["title"].lower():
                self._activate_window(w["id"])
                self._expected_window = w["id"]
                return w["id"]
        raise BackendUnavailable(
            f"no visible window title matches {title!r}")

    def _focus_new_window(self, before, attempts: int = 40) -> bool:
        """Poll for a window that appeared after launch and activate
        it (new windows can stay behind fullscreen/chrome windows on
        a busy desktop — live Calc flow failed exactly this way)."""
        for _ in range(attempts):
            new = [w for w in self._visible_window_ids() if w not in before]
            if new:
                self._activate_window(new[-1])
                self._expected_window = new[-1]
                return True
            time.sleep(0.5)
        return False

    def open_app(self, app):
        if not shutil.which("gtk-launch"):
            raise BackendUnavailable("gtk-launch not found; cannot launch apps over X11 input.")
        before = set(self._visible_window_ids())
        _gtk_launch(app)
        try:
            self._focus_new_window(before, attempts=60)
            self._track_focus()
        except Exception:
            pass  # focus is best-effort; launch already succeeded
    def send_message(self, text):
        self.type_text(text)
        self.press_key(("Return",))
    def delete_file(self, target):
        raise BackendUnavailable(
            "OpenSkydive never permanently deletes files automatically; "
            "the user confirmed action must be performed by the user.")
    def get_pointer(self):
        try:
            r = subprocess.run(["xdotool", "getmouselocation", "--shell"],
                               capture_output=True, text=True, timeout=5, check=True)
        except Exception:
            return None
        vals = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        try:
            return (int(vals["X"]), int(vals["Y"]))
        except (KeyError, ValueError):
            return None


class WaylandInputBackend:
    """Wayland via ydotool/wtype where the compositor permits (no fallthrough)."""

    name = "wayland"

    def __init__(self):
        if not os.environ.get("WAYLAND_DISPLAY"):
            raise BackendUnavailable(
                "Wayland input requires WAYLAND_DISPLAY (not set). Under "
                "Wayland, global input needs xdg-desktop-portal RemoteDesktop "
                "consent or compositor-permitted tools (ydotool/wtype); "
                "OpenSkydive does not bypass compositor security.")
        self.tool = next((t for t in ("ydotool", "wtype") if shutil.which(t)), None)
        self._vk = None
        self._ptr = None
        if self.tool is None:
            # Pure-Python virtual-keyboard fallback (no external binary);
            # connects lazily on first use and needs libxkbcommon then.
            self.tool = "wlvirtual"

    def _virtual(self):
        if self._vk is None:
            from .wlvirtual import WlVirtualKeyboardClient
            self._vk = WlVirtualKeyboardClient()
        return self._vk

    def _pointer(self):
        if self._ptr is None:
            from .wlpointer import WlVirtualPointerClient
            self._ptr = WlVirtualPointerClient()
        return self._ptr

    def _sway_drag(self, x1, y1, x2, y2) -> bool:
        """Sway IPC move fallback: find the container at (x1,y1) via
        get_tree and move it by the drag delta with relative moves
        (avoids sway's absolute-position titlebar offset)."""
        if not os.environ.get("SWAYSOCK") or not shutil.which("swaymsg"):
            return False
        try:
            out = subprocess.run(["swaymsg", "-t", "get_tree"],
                                 capture_output=True, text=True, timeout=15)
            tree = json.loads(out.stdout)
        except Exception:
            return False
        target = None

        def walk(n):
            nonlocal target
            rect = n.get("rect") or {}
            if (n.get("app_id")
                    and rect.get("x", 0) <= x1 < rect.get("x", 0) + rect.get("width", 0)
                    and rect.get("y", 0) <= y1 < rect.get("y", 0) + rect.get("height", 0)):
                area = rect.get("width", 0) * rect.get("height", 0)
                if target is None or area < target[1]:
                    target = (n["id"], area)
            for c in n.get("nodes", []):
                walk(c)
            for c in n.get("floating_nodes", []):
                walk(c)

        walk(tree)
        if target is None:
            return False
        cid = target[0]
        dx, dy = x2 - x1, y2 - y1
        cmds = []
        if dx > 0:
            cmds.append(f"[con_id={cid}] move right {dx} px")
        elif dx < 0:
            cmds.append(f"[con_id={cid}] move left {-dx} px")
        if dy > 0:
            cmds.append(f"[con_id={cid}] move down {dy} px")
        elif dy < 0:
            cmds.append(f"[con_id={cid}] move up {-dy} px")
        for cmd in cmds:
            try:
                r = subprocess.run(["swaymsg", cmd], capture_output=True,
                                   text=True, timeout=15)
                res = json.loads(r.stdout or "[]")
                if not res or not res[0].get("success"):
                    return False
            except Exception:
                return False
        return True

    def close(self) -> None:
        if self._vk is not None:
            self._vk.close()
            self._vk = None
        if self._ptr is not None:
            self._ptr.close()
            self._ptr = None

    def _ydotool(self, *args, stdin_text=None):
        _run(["ydotool", *args], stdin_text=stdin_text)

    def move(self, x, y):
        if self.tool == "ydotool":
            self._ydotool("mousemove", "-x", str(x), "-y", str(y))
        else:
            self._pointer().motion_to(x, y)
    def click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC0")
        else:
            self._pointer().click_at(x, y)
    def double_click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC0", "0xC0")
        else:
            self._pointer().click_at(x, y, count=2)
    def right_click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC1")
        else:
            from .wlpointer import BTN_RIGHT
            self._pointer().click_at(x, y, button=BTN_RIGHT)
    def drag(self, x1, y1, x2, y2):
        if self.tool == "ydotool":
            self.move(x1, y1)
            self._ydotool("mousedown", "0xC0"); self.move(x2, y2); self._ydotool("mouseup", "0xC0")
        elif self._sway_drag(x1, y1, x2, y2):
            return
        else:
            self._pointer().drag(x1, y1, x2, y2)
    def scroll(self, direction, amount=3, x=None, y=None):
        if self.tool == "ydotool":
            self._ydotool("click", "0xC4" if direction == "up" else "0xC5")
        else:
            self._pointer().scroll(direction, amount)
    def type_text(self, text):
        if self.tool == "wlvirtual":
            self._virtual().type_text(text)
        elif self.tool == "ydotool":
            self._ydotool("type", stdin_text=text)  # text via stdin, never shell
        else:
            _run(["wtype", "-"], stdin_text=text)
    @staticmethod
    def _wtype_key_argv(keys) -> list[str]:
        """atx/wtype syntax (live-proven under sway):
        ``wtype -P Return -p Return`` for a plain key,
        ``wtype -M ctrl c -m ctrl`` for a modifier chord."""
        keys = [str(k) for k in keys]
        if len(keys) == 1:
            return ["wtype", "-P", keys[0], "-p", keys[0]]
        mods, key = keys[:-1], keys[-1]
        argv = ["wtype"]
        for m in mods:
            argv += ["-M", m]
        argv.append(key)
        for m in reversed(mods):
            argv += ["-m", m]
        return argv

    def press_key(self, keys):
        if self.tool == "wlvirtual":
            self._virtual().press_key(tuple(keys))
        elif self.tool == "ydotool":
            self._ydotool("key", "+".join(str(k) for k in keys))
        else:
            _run(self._wtype_key_argv(keys))
    def open_app(self, app):
        if not shutil.which("gtk-launch"):
            raise BackendUnavailable("gtk-launch not found; cannot launch apps on Wayland.")
        _gtk_launch(app)
    def send_message(self, text):
        self.type_text(text); self.press_key(("Return",))
    def delete_file(self, target):
        raise BackendUnavailable(
            "OpenSkydive never permanently deletes files automatically; "
            "the user must perform it.")
    def get_pointer(self):
        return None  # no portable Wayland pointer query; takeover via portal events
    def list_windows(self):
        # No portable Wayland window enumeration (compositor-specific
        # IPC only, e.g. sway get_tree) — unsupported, like delete_file.
        raise BackendUnavailable(
            "Wayland window listing is not supported: no portable "
            "compositor-independent window enumeration API.")
    def activate_window(self, title):
        raise BackendUnavailable(
            "Wayland window activation is not supported: no portable "
            "compositor-independent window-focus API.")


def resolve_input_backend(kind: str):
    kind = (kind or "auto").lower()
    if kind == "synthetic":
        return SyntheticInputBackend(), "synthetic"
    if kind == "x11":
        return X11InputBackend(), "x11 (xdotool)"
    if kind == "wayland":
        return WaylandInputBackend(), "wayland (ydotool/wtype)"
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            return WaylandInputBackend(), "wayland (ydotool/wtype)"
        if os.environ.get("DISPLAY"):
            return X11InputBackend(), "x11 (xdotool)"
        return SyntheticInputBackend(), "synthetic (no DISPLAY/WAYLAND_DISPLAY found)"
    raise BackendUnavailable(f"unknown input backend: {kind!r}")


# Post-action pacing (scaled 1/cursor_speed). Kept small: input backends
# are synchronous and the session's fresh-frame wait already gives apps a
# chance to react; long sleeps here stacked up per step in multi-step
# click/navigation flows. "wait" is a planning no-op and is not paced.
_BASE_DELAY = {"move": 0.01, "click": 0.02, "double_click": 0.03,
               "right_click": 0.02, "drag": 0.05, "scroll": 0.015,
               "type": 0.01, "key": 0.015, "open_app": 0.05,
               "activate_window": 0.02, "wait": 0.0}


class ActionPreempted(Exception):
    """Raised when a poll callback fires during pacing sleep: the
    backend action already happened, but the rest of the pacing
    delay is skipped so a queued steer can preempt (F3)."""


class ActionExecutor:
    """Executes safety-approved actions; cursor speed scales pacing (F8).

    `poll` (optional): zero-arg callable consulted between pacing
    sleep chunks; when it returns True, ActionPreempted is raised
    after the backend action, cutting the remaining delay short.
    Without poll, pacing is a single sleep (legacy behaviour)."""

    def __init__(self, backend, cursor_speed: float = 1.0, sleep=time.sleep,
                 poll=None):
        if not 0.1 <= cursor_speed <= 10.0:
            raise ValueError("cursor_speed must be within 0.1..10")
        self.backend, self.cursor_speed, self._sleep = backend, float(cursor_speed), sleep
        self._poll = poll

    def _pace(self, delay: float) -> None:
        if self._poll is None:
            self._sleep(delay)
            return
        remaining = delay
        while remaining > 0:
            chunk = min(0.01, remaining)
            self._sleep(chunk)
            remaining -= chunk
            if self._poll():
                raise ActionPreempted("pacing preempted by poll callback")

    def execute(self, action: Action) -> float:
        b, a = self.backend, action.args
        kind = action.kind
        if kind == "move": b.move(a["x"], a["y"])
        elif kind == "click": b.click(a.get("x", 0), a.get("y", 0))
        elif kind == "double_click": b.double_click(a.get("x", 0), a.get("y", 0))
        elif kind == "right_click": b.right_click(a.get("x", 0), a.get("y", 0))
        elif kind == "drag":
            b.drag(a.get("x1", a.get("x", 0)), a.get("y1", a.get("y", 0)), a["x"], a["y"])
        elif kind == "scroll": b.scroll(a.get("direction", "down"), int(a.get("amount", 3)))
        elif kind == "type": b.type_text(str(a.get("text", "")))
        elif kind == "key": b.press_key(tuple(a.get("keys", [])) or ("Return",))
        elif kind == "open_app": b.open_app(str(a.get("app", "")))
        elif kind == "activate_window": b.activate_window(str(a.get("title", "")))
        elif kind == "send_message": b.send_message(str(a.get("text", "")))
        elif kind == "delete_file": b.delete_file(str(a.get("target", "")))
        elif kind in ("wait", "annotate", "overlay_text", "speak"):
            pass  # handled by session/overlay, no desktop input
        else:  # pragma: no cover - Action validates kinds
            raise ValueError(f"cannot execute kind {kind!r}")
        delay = _BASE_DELAY.get(kind, 0.02) / self.cursor_speed
        if delay > 0:
            self._pace(delay)
        return delay
