# Testing OpenSkydive on Linux Mint — implementation & test plan

This plan lets you verify the OpenSkydive implementation from a
clean Linux Mint machine (physical or VM), with no API keys and
no GPU. Everything core is pure Python ≥3.10 (stdlib only);
live desktop tests use distro packages (xdotool, scrot, sway,
grim, foot, pipewire) instead of the from-source Termux builds
documented in `docs/BUILDING-TOOLS.md` (those patches are only
needed on Android/Termux).

Reference expectations for every capability live in `SPEC.md`
(parity rows F1–F17) and measured baselines in
`docs/BENCHMARKS.md`.

## 0. System preparation

Mint 21.x (Ubuntu 22.04 base, Python 3.10) and Mint 22.x
(Ubuntu 24.04 base, Python 3.12) both satisfy the ≥3.10
requirement.

```bash
sudo apt update
sudo apt install -y git python3 python3-pip python3-tk scrot maim \
  xdotool xterm openbox sway grim wtype foot libgtk-layer-shell0
# virtual-keyboard/pointer input is built in (wlvirtual/wlpointer);
# ydotool is optional and not required:
# sudo apt install -y ydotool   # needs /dev/uinput access (input group)
```

Portal stack (advanced section 4, distro packages):

```bash
sudo apt install -y pipewire wireplumber xdg-desktop-portal \
  xdg-desktop-portal-wlr gstreamer1.0-pipewire gstreamer1.0-tools
```

Session type matters for the X11 tests. In Mint's login screen,
choose the **Xorg** session (e.g. “Cinnamon on Xorg”):

```bash
echo "$XDG_SESSION_TYPE"   # expect: x11 for section 3
python3 --version          # expect: >= 3.10
```

## 1. Clone + headless verification (no display needed)

```bash
git clone https://github.com/vipulgote1999/openskydive.git
cd openskydive
python3 -m unittest discover -s tests
# expect: OK (live tests skipped — they are opt-in gated)

python3 -m openskydive --demo
# expect: DEMO OK (text + voice-mode + risky-denied + takeover + Esc-Esc)
```

Installed-entrypoint smoke test (Ubuntu 24.04/Mint 22 mark pip
“externally managed”, so use a venv):

```bash
python3 -m venv .venv && .venv/bin/pip install .
.venv/bin/openskydive --demo   # expect: DEMO OK
```

## 2. Provider smoke tests (no real API keys)

```bash
# Fixture OpenAI-compatible server on a real localhost socket:
python3 scripts/mock_openai_server.py --port 8766 &
OPENAI_API_KEY=test OPENAI_BASE_URL=http://127.0.0.1:8766/v1 \
  python3 -m openskydive --backend openai-compatible \
  --display-backend synthetic --instruction "click at 100, 80"
# expect: an executed click event

# Dexter bridge preset (simulated manipulator, no weights/GPU):
OPENSKYDIVE_DEXTER_CMD="python3 $PWD/scripts/dexter_bridge.py" \
  python3 -m openskydive --backend dexter \
  --display-backend synthetic --instruction "click at 100, 80"
# expect: executed click (move+click gesture chunk coalesced)

# Benchmark matrix (local modes need no display/stack):
python3 scripts/benchmark.py                 # synthetic/mock suite
python3 scripts/benchmark.py --dexter-session
python3 scripts/benchmark.py --realtime-session
python3 scripts/benchmark.py --fallback-session
# expect: PASS lines matching docs/BENCHMARKS.md shapes
```

## 3. X11 live tests (real Xorg session)

Run these from the Xorg desktop session (tests open real xterm
windows; disable screen lock during the run):

```bash
OPENSKYDIVE_LIVE_X11=1 python3 -m unittest tests.test_live_x11 -v
# covers: xterm typing proof, Tk overlay + STOP button, global
# Esc-Esc grab while another window is focused, overlay restyle
# visible in screenshots, voice-stream early action, realtime and
# fallback session clicks, second-screen capture (skipped unless
# OPENSKYDIVE_LIVE_X11_2SCREEN=1 with a second monitor)

OPENSKYDIVE_LIVE_X11=1 OPENSKYDIVE_LIVE_X11_DRAG=1 \
  python3 -m unittest tests.test_live_x11.TestLiveX11Drag -v
# window-titlebar drag: needs a WM with a Titlebar Move binding
# (Mint's default muffin provides one). If your WM lacks it, use
# OPENSKYDIVE_X11_DRAG_ALT=1 (Alt+client drag) for the backend.

python3 scripts/benchmark.py --live             # X11 typing tasks
python3 scripts/benchmark.py --live-x11-session # mock-provider session
python3 scripts/benchmark.py --live-x11-http-session
```

## 4. Wayland live tests (headless sway, no login session needed)

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
printf '' > /tmp/sway-empty.conf
SHELL=/bin/sh WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 \
  sway -c /tmp/sway-empty.conf &
sleep 5
export WAYLAND_DISPLAY=wayland-1
export SWAYSOCK=$(ls "$XDG_RUNTIME_DIR"/sway-ipc.*.sock | head -1)

OPENSKYDIVE_LIVE_WLVIRTUAL=1 OPENSKYDIVE_LIVE_WLPOINTER=1 \
  python3 -m unittest \
  tests.test_live_wayland.TestLiveWlVirtualTyping \
  tests.test_live_wayland.TestLiveWlPointerClickFocus -v
# pure-Python virtual keyboard typing into foot + virtual-pointer
# click transferring focus between two foot windows

OPENSKYDIVE_LIVE_WLVIRTUAL=1 \
  python3 -m unittest tests.test_live_wayland.TestLiveLayerShellStyle -v
# layer-shell overlay draw/annotate/restyle visible in grim captures
# (needs grim + libgtk-layer-shell0, installed above)

python3 scripts/benchmark.py --live-wayland     # grim+wtype tasks
```

Portal ScreenCast live tests (needs the portal stack from
section 0; on a desktop session the frontend auto-activates, but
for automation use headless sway plus a non-interactive chooser):

```bash
mkdir -p ~/.config/xdg-desktop-portal-wlr
swaymsg -t get_outputs   # note your output name, e.g. HEADLESS-1
cat > ~/.config/xdg-desktop-portal-wlr/config <<'EOF'
[screencast]
chooser_cmd=head -1
chooser_type=dmenu
output_name=HEADLESS-1
EOF
# start user services if not running (desktop session usually has them):
systemctl --user start pipewire wireplumber

OPENSKYDIVE_LIVE_PORTAL=1 OPENSKYDIVE_LIVE_WLVIRTUAL=1 \
  python3 -m unittest tests.test_live_wayland -v
python3 scripts/benchmark.py --live-session
python3 scripts/benchmark.py --live-portal-http-session
```

Notes: `grim` named-output capture honours
`OPENSKYDIVE_WAYLAND_OUTPUT`. The Android-specific portal
frontend denial (`AccessDenied` on `/proc/<pid>/root`) does not
apply on Mint/glibc; the stock frontend is expected to work,
and OpenSkydive’s direct implementation path is the fallback.

## 5. Safety/privacy checks

- `--demo` includes the risky-action-denied and
  takeover/Esc-Esc scenarios — confirm those events appear.
- Frames/audio are transient by default: no frame files are
  written unless `--retain-frames` is passed; audio WAVs are
  deleted after transcription.
- Optional events log is text/arguments only:
  `--events-json events.jsonl`, then verify with
  `python3 scripts/replay_events.py events.jsonl`.

## 6. Results reporting template

Please report back with this block filled in:

```text
Mint version:        (lsb_release -d)
Session type:        (echo $XDG_SESSION_TYPE)  X11 / wayland
Python:              (python3 --version)
Suite (headless):    OK (skipped=N) ?
Demo:                DEMO OK ?
Installed entrypoint: PASS/FAIL?
X11 live class:      PASS/FAIL/skip per test (paste -v tail)
Wayland wlvirtual:   PASS/FAIL?
Wlpointer focus:     PASS/FAIL?
Layer-shell style:   PASS/FAIL/skip?
Portal capture:      PASS/FAIL/skip? (portal-wlr version: apt policy xdg-desktop-portal-wlr)
Portal HTTP session: PASS/FAIL/skip?
Benchmarks:          paste --live / --live-x11-session / --live-session summaries
Deviations/issues:   anything unexpected, with the exact command + output
```

## 7. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `tkinter` import errors | `sudo apt install python3-tk` |
| X11 tests all skip | Not in an Xorg session, or `DISPLAY` unset; check `echo $XDG_SESSION_TYPE` |
| “scrot produced an empty capture” | Stale `DISPLAY`; run inside the graphical session, not a plain SSH/tty shell |
| Wayland tests skip | Missing env gates (`OPENSKYDIVE_LIVE_WLVIRTUAL=1` etc.) or binaries (`grim`, `foot`, `sway`) — see section 4 |
| Portal: no frame within timeout | Check `journalctl --user -u wireplumber -n 50`; verify `output_name` matches `swaymsg -t get_outputs`; ensure `gstreamer1.0-pipewire` is installed |
| ydotool permission errors | `/dev/uinput` access (input group/udev) — not required; built-in wlvirtual/wlpointer are the default path |
| pip “externally-managed-environment” | Use the venv flow in section 1 (or `pipx install .`) |
| Titlebar drag does not move window | WM lacks a Titlebar Move binding; use `OPENSKYDIVE_X11_DRAG_ALT=1` (Alt+client drag) |

## 8. Acceptance criteria

- Headless suite and `--demo` pass from a clean clone.
- X11 live class passes in an Xorg session (typing, Tk stop,
  global Esc-Esc grab at minimum).
- At least wlvirtual typing and wlpointer focus-transfer pass
  under headless sway.
- Benchmark summaries are in the same format/shape as
  `docs/BENCHMARKS.md` (numbers may differ by hardware).
- Anything failing gets a section-6 report with exact commands
  and output tails, so gaps can be turned into new loops.
