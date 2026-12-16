"""OpenSkydive panel for the xed editor via Gtk.Socket embedding.

Peas WindowActivatable plugin (API modelled on xed's joinlines plugin).
On activate it adds a Gtk.Socket as a side-panel item, spawns the Tk
panel subprocess (scripts/xed_panel_tk.py, which builds a real
AgentSession + ControlWindow Frame and prints its root XID to stdout),
reads the XID line on a reader thread, and reparents the Tk window into
the socket with socket.add_id(xid) from the GTK main thread.

The Tk child must run under a Python with tkinter (system python3 here
has none): /tmp/opencode/osd-dexter-client/bin/python (3.13) with
TCL_LIBRARY/TK_LIBRARY pointed at the uv Tcl/Tk 9.0 install. Override
with $OPENSKYDIVE_TK_PYTHON / $OPENSKYDIVE_XED_PANEL_SCRIPT /
$OPENSKYDIVE_PANEL_INSTRUCTION if needed.

Install: copy this package + openskydivepanel.plugin to
~/.local/share/xed/plugins/ and append "openskydivepanel" to the dconf
list /org/x/editor/plugins/active-plugins (preserving existing entries).
Child stderr is appended to /tmp/opencode/xed-panel-tk.log.
"""
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from gi.repository import GLib, GObject, Gtk, Xed

_XID_RE = re.compile(r"(\d{3,})")
_LABEL_WAITING = "OpenSkydive panel: starting embedded Tk subprocess…"
_LABEL_EMBEDDED = "OpenSkydive panel (embedded Tk)"
_LABEL_FAILED = "OpenSkydive panel: failed to start (see xed-panel-tk.log)"


def _find_tk_python() -> str:
    candidates = [
        os.environ.get("OPENSKYDIVE_TK_PYTHON"),
        "/tmp/opencode/osd-dexter-client/bin/python",
        sys.executable,
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return candidates[1]


def _find_panel_script() -> str:
    env = os.environ.get("OPENSKYDIVE_XED_PANEL_SCRIPT")
    if env:
        return env
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "scripts" / "xed_panel_tk.py"
        if cand.is_file():
            return str(cand)
    return "/home/vipul/Project/openskydive/scripts/xed_panel_tk.py"


def _find_icon_dir():
    """Repo assets dir holding openskydive-icon.png, if locatable."""
    env = os.environ.get("OPENSKYDIVE_ICON_DIR")
    if env and (Path(env) / "openskydive-icon.png").is_file():
        return env
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "assets"
        if (cand / "openskydive-icon.png").is_file():
            return str(cand)
    default = "/home/vipul/Project/openskydive/assets"
    if (Path(default) / "openskydive-icon.png").is_file():
        return default
    return None


def _child_env() -> dict:
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    env["PYTHONUNBUFFERED"] = "1"
    uv_lib = os.path.expanduser(
        "~/.local/share/uv/python/"
        "cpython-3.13.15-linux-x86_64-gnu/lib")
    if os.path.isdir(os.path.join(uv_lib, "tcl9.0")):
        env["TCL_LIBRARY"] = os.path.join(uv_lib, "tcl9.0")
    if os.path.isdir(os.path.join(uv_lib, "tk9.0")):
        env["TK_LIBRARY"] = os.path.join(uv_lib, "tk9.0")
    env.setdefault("OPENSKYDIVE_PANEL_INSTRUCTION", "click at 960, 540")
    return env


def _log_path() -> str:
    env = os.environ.get("OPENSKYDIVE_XED_PANEL_LOG")
    if env:
        return env
    if os.path.isdir("/tmp/opencode"):
        return "/tmp/opencode/xed-panel-tk.log"
    return "/tmp/xed-panel-tk.log"


class OpenSkydivePanelPlugin(GObject.Object, Xed.WindowActivatable):
    __gtype_name__ = "OpenSkydivePanelPlugin"

    window = GObject.property(type=Xed.Window)

    def __init__(self):
        GObject.Object.__init__(self)
        self._proc = None
        self._log_fh = None
        self._xid = None
        self._embedded = False
        self._active = False

    # -- Peas lifecycle -------------------------------------------------
    def do_activate(self):
        self._active = True

        self._label = Gtk.Label(label=_LABEL_WAITING)
        self._label.set_xalign(0)
        self._label.set_line_wrap(True)

        self._socket = Gtk.Socket()
        # Height only: requesting the panel's full 540px width forces
        # the side paned to allocate the socket partly off-screen
        # (negative x offset) when the stored sidebar width is smaller.
        self._socket.set_size_request(-1, 248)
        def _on_realize(*_a):
            self._log("socket realized")
            self._try_embed()
        self._socket.connect("realize", _on_realize)
        self._socket.connect("plug-added", lambda *_a: self._log("plug-added"))
        self._socket.connect("plug-removed",
                             lambda *_a: self._log("plug-removed"))

        self._box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._box.pack_start(self._label, False, False, 0)
        self._box.pack_start(self._socket, True, True, 0)
        self._box.show_all()

        panel = self.window.get_side_panel()
        panel.add_item(self._box, "OpenSkydive", self._icon_name())
        panel.activate_item(self._box)
        panel.show()
        self._widen_sidebar()
        self._log(f"side panel items={panel.get_n_items()} "
                  f"box_visible={self._box.get_visible()}")

        # Poll on the GTK main thread: embedding needs the socket
        # realized, which only happens once the panel page is mapped;
        # a one-shot idle callback from the reader thread can fire
        # before that and never be retried.
        self._poll_state = None
        self._poll_id = GLib.timeout_add(500, self._poll_embed)

        self._spawn_child()

    def do_deactivate(self):
        self._active = False
        poll_id = getattr(self, "_poll_id", None)
        if poll_id:
            try:
                GLib.source_remove(poll_id)
            except Exception:
                pass
            self._poll_id = None
        self._terminate_child()
        self._restore_sidebar()
        try:
            panel = self.window.get_side_panel()
            panel.remove_item(self._box)
        except Exception:
            pass
        try:
            self._box.destroy()
        except Exception:
            pass

    # -- sidebar width ---------------------------------------------------
    # The embedded Tk panel is 540px wide; xed's default sidebar is
    # 200px and clips it. Widen via the same dconf key xed persists
    # (/org/x/editor/state/window/side-panel-size), remembering the
    # user's width and restoring it on deactivate. Best-effort: any
    # failure leaves the sidebar as-is (panel still usable clipped).

    _SIDEBAR_KEY = "/org/x/editor/state/window/side-panel-size"
    _SIDEBAR_TARGET = 560

    def _dconf(self, *args):
        import shutil
        import subprocess
        if not shutil.which("dconf"):
            return None
        try:
            r = subprocess.run(["dconf", *args], capture_output=True,
                               text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else None
        except Exception:
            return None

    def _find_paned(self):
        # xed's side panel lives in a Gtk.Paned; its position is the
        # live sidebar width. The dconf key alone only applies to
        # NEW windows (live-verified: writing it mid-run did not
        # move the existing paned), so set the paned position too.
        # Walk the full ancestor chain (the paned can sit deeper
        # than a dozen levels), preferring a HORIZONTAL paned.
        w = self.window.get_side_panel()
        chain = []
        found = None
        for _ in range(40):
            if w is None:
                break
            chain.append(type(w).__name__)
            if isinstance(w, Gtk.Paned) and found is None:
                try:
                    if w.get_orientation() == Gtk.Orientation.HORIZONTAL:
                        found = w
                except Exception:
                    found = w
            w = w.get_parent()
        if found is None and not getattr(self, "_paned_logged", False):
            self._paned_logged = True
            self._log(f"no horizontal paned found; chain={chain}")
        return found

    def _widen_sidebar(self):
        self._prev_sidebar = self._dconf("read", self._SIDEBAR_KEY)
        self._prev_paned_pos = None
        paned = self._find_paned()
        if paned is not None:
            try:
                _pos = paned.get_position()
                if _pos > 0:
                    self._prev_paned_pos = _pos
                if _pos < self._SIDEBAR_TARGET:
                    paned.set_position(self._SIDEBAR_TARGET)
            except Exception:
                pass
        try:
            cur = int(self._prev_sidebar) if self._prev_sidebar else 0
        except ValueError:
            cur = 0
        if cur < self._SIDEBAR_TARGET:
            self._dconf("write", self._SIDEBAR_KEY,
                        str(self._SIDEBAR_TARGET))
        self._log(f"sidebar widened -> {self._SIDEBAR_TARGET} "
                  f"(paned was {self._prev_paned_pos}, "
                  f"dconf was {cur or '?'})")

    def _ensure_wide(self):
        """Apply the widened paned position once allocated (the
        activate-time position is 0 pre-allocation and gets
        overridden by xed's allocation from its startup width).
        Called from the embed poll until embedded."""
        paned = self._find_paned()
        if paned is None:
            return
        try:
            pos = paned.get_position()
            if pos <= 0:
                return
            if getattr(self, "_prev_paned_pos", None) is None:
                self._prev_paned_pos = pos
            if pos < self._SIDEBAR_TARGET:
                paned.set_position(self._SIDEBAR_TARGET)
        except Exception:
            pass

    def _restore_sidebar(self):
        paned = self._find_paned()
        if paned is not None and self._prev_paned_pos is not None:
            try:
                paned.set_position(self._prev_paned_pos)
            except Exception:
                pass
        prev = getattr(self, "_prev_sidebar", None)
        if prev:
            self._dconf("write", self._SIDEBAR_KEY, prev)
        self._log(f"sidebar restored (paned={self._prev_paned_pos}, "
                  f"dconf={prev})")

    # -- icon ------------------------------------------------------------
    def _icon_name(self) -> str:
        """Prefer the repo asset openskydive-icon.png (unthemed icon via
        an IconTheme search path); fall back to a stock icon name."""
        icon_dir = _find_icon_dir()
        if icon_dir:
            try:
                theme = Gtk.IconTheme.get_default()
                add_path = (getattr(theme, "append_search_path", None)
                            or getattr(theme, "add_search_path", None))
                if add_path is not None:
                    add_path(icon_dir)
                if theme.has_icon("openskydive-icon"):
                    return "openskydive-icon"
            except Exception as exc:
                self._log(f"icon theme lookup failed: {exc}")
        return "utilities-terminal"

    # -- Tk subprocess ---------------------------------------------------
    def _spawn_child(self):
        script = _find_panel_script()
        python = _find_tk_python()
        try:
            self._log_fh = open(_log_path(), "a", buffering=1)
        except OSError:
            self._log_fh = subprocess.DEVNULL
        try:
            self._proc = subprocess.Popen(
                [python, script],
                stdout=subprocess.PIPE,
                stderr=self._log_fh,
                stdin=subprocess.DEVNULL,
                env=_child_env(),
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            self._log(f"spawn failed: {python} {script}: {exc}")
            self._label.set_text(_LABEL_FAILED)
            return
        self._log(f"spawned Tk child pid={self._proc.pid} "
                  f"python={python} script={script}")
        threading.Thread(target=self._read_xid, daemon=True,
                         name="openskydive-xed-xid-reader").start()

    def _read_xid(self):
        """Reader thread: first integer line on child stdout is the XID."""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if not self._active:
                    return
                m = _XID_RE.search(line.strip())
                if m and (line.strip() == m.group(1)
                          or "xid" in line.lower()):
                    self._xid = int(m.group(1))
                    self._log(f"child announced XID {self._xid}")
                    GLib.idle_add(self._try_embed)
                    break
        except Exception as exc:
            self._log(f"xid reader error: {exc}")
        # Drain remaining child output so its stdout pipe never fills.
        try:
            for _line in proc.stdout:
                pass
        except Exception:
            pass
        if self._active and self._xid is None:
            GLib.idle_add(self._mark_failed)

    def _mark_failed(self):
        if self._active:
            self._label.set_text(_LABEL_FAILED)
        return False

    # -- embedding (GTK main thread only) --------------------------------
    def _poll_embed(self):
        """Timeout poll (main thread): keep the panel page active and
        embed as soon as the socket is realized. Returns True to keep
        polling. Logs only on state changes."""
        if not self._active or self._embedded:
            return False
        try:
            panel = self.window.get_side_panel()
            # The notebook keeps our page's visible flag set even when
            # another page (e.g. file browser, activated later) is
            # current, leaving the socket unrealized. Re-activate our
            # page until embedded (polling stops after embed, so the
            # user can switch tabs freely afterwards).
            panel.activate_item(self._box)
            panel.show()
            self._ensure_wide()
            state = (self._xid, self._socket.get_realized(),
                     self._socket.get_mapped(), self._box.get_visible(),
                     panel.get_n_items())
            if state != self._poll_state:
                self._poll_state = state
                self._log(f"poll xid={state[0]} realized={state[1]} "
                          f"mapped={state[2]} box_visible={state[3]} "
                          f"panel_items={state[4]}")
        except Exception as exc:
            self._log(f"poll error: {exc}")
            return False
        self._try_embed()
        return not self._embedded

    def _try_embed(self):
        if not self._active or self._xid is None or self._embedded:
            return False
        if not self._socket.get_realized():
            return False  # realize handler retries once mapped
        try:
            self._socket.add_id(self._xid)
        except Exception as exc:
            self._log(f"socket.add_id({self._xid}) failed: {exc}")
            self._label.set_text(_LABEL_FAILED)
            return False
        self._embedded = True
        self._label.set_text(_LABEL_EMBEDDED)
        self._socket.show()
        try:
            self.window.get_side_panel().activate_item(self._box)
        except Exception:
            pass
        self._log(f"embedded XID {self._xid} into Gtk.Socket")
        return False

    # -- cleanup ----------------------------------------------------------
    def _terminate_child(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
            except Exception as exc:
                self._log(f"child terminate error: {exc}")
        if self._log_fh not in (None, subprocess.DEVNULL):
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None

    def _log(self, msg):
        try:
            print(f"[openskydivepanel] {msg}", flush=True)
        except Exception:
            pass
