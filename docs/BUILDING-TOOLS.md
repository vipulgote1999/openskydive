# Building grim + wtype from source (Termux/Android notes)

OpenSkydive probes for `grim` (Wayland capture) and `wtype` (Wayland
virtual-keyboard input) on PATH; neither is packaged in Termux's repos.
Both are small C tools and build cleanly from source once three Android
portability snags are patched in your *local* build copies (nothing is
vendored into this repo):

```bash
pkg install -y ninja sway foot
python3 -m pip install --no-deps meson   # meson is not in Termux repos

# grim — https://gitlab.freedesktop.org/emersion/grim
git clone --depth 1 https://gitlab.freedesktop.org/emersion/grim ~/grim-src
cd ~/grim-src
meson setup build -Dman-pages=disabled \
  -Dc_args="-D_GNU_SOURCE -Wno-implicit-function-declaration -Wno-error=implicit-function-declaration"
ninja -C build   # needs the two patches below first

# wtype — https://github.com/atx/wtype
git clone --depth 1 https://github.com/atx/wtype ~/wtype-src
cd ~/wtype-src && meson setup build && ninja -C build  # after patch below
```

Local patches applied to the build copies (re-apply after `git pull`):

1. **grim `buffer.c`** — Termux's libc lacks `shm_open`/`shm_unlink`, and
   `_POSIX_C_SOURCE=200809L` hides the declaration anyway. Replace
   `anonymous_shm_open()` with memfd-only:
   `syscall(SYS_memfd_create, "grim", 0x0001)` (MFD_CLOEXEC), falling
   back to `mkstemp()` under `$TMPDIR` + immediate `unlink`. Also delete
   the now-unused `randname()` helper (`-Werror`).
2. **grim `main.c`** — `wordexp`/`wordfree` are missing in Termux libc.
   Replace the `XDG_PICTURES_DIR` expansion with manual code: trim
   whitespace/quotes, expand a leading `$HOME` against `getenv("HOME")`.
3. **wtype `main.c`** — its keymap temp file is hardcoded to
   `/tmp/wtype-XXXXXX`, and `/tmp` is not writable by Termux users
   (`Failed to create the temporary keymap file`). Build the template
   from `$TMPDIR` instead:
   `snprintf(filename, "%s/wtype-XXXXXX", getenv("TMPDIR") ?: "/tmp")`.

Verified live with these builds: headless sway
(`WLR_BACKENDS=headless sway`) + grim PNG capture, and wtype text/Return
typed into a foot shell (`tests/test_live_wayland.py`, opt-in via
`OPENSKYDIVE_LIVE_WAYLAND=1`). `ydotool` remains unproven: `/dev/uinput`
is permission-denied in Termux.

## gtk-layer-shell (Termux package)

`pkg install gtk-layer-shell` from the Termux x11 repo (no patches
needed); OpenSkydive loads libgtk-layer-shell via ctypes at runtime
and falls back to notify-send/headless when absent.

## wlvirtual (built-in fallback)

No external binary needed: OpenSkydive's pure-Python Wayland
virtual-keyboard client (openskydive/wlvirtual.py) generates its
keymap at runtime via libxkbcommon + xkb rules data (evdev/pc105/us)
and speaks zwp_virtual_keyboard_v1 directly. WaylandInputBackend
preference: ydotool > wtype > wlvirtual. Needs a compositor permitting
virtual keyboards (e.g. wlroots/sway); pointer input still needs ydotool.

## wlpointer (built-in pointer fallback)

No external binary needed: OpenSkydive's pure-Python
zwlr_virtual_pointer_v1 client (openskydive/wlpointer.py) speaks the
Wayland wire protocol directly over the compositor socket (relative
motion from a tracked position starting at the output centre,
640x360 by default). WaylandInputBackend preference: ydotool >
wtype+wlpointer > wlvirtual+wlpointer.
