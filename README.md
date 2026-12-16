# OpenSkydive

A clean-room, **Linux-first digital twin of OpenAI Skydive** — the
computer-use interface OpenAI describes at
<https://openai.com/index/meet-skydive/> (“tell it what you want, by
speaking or typing, and watch it happen in real time”). OpenSkydive does
the same kind of thing on Linux: it watches the desktop as a continuous
frame stream, plans actions, acts with the mouse/keyboard, annotates your
screen, and always lets you take over or stop it instantly.

**Not affiliated with OpenAI.** Built from OpenAI's public description
only (see [`SPEC.md`](SPEC.md) for the full parity matrix and evidence
ledger). Python ≥3.10, **standard library only** — builds from a clean
clone anywhere, nothing to pre-download.

![OpenSkydive](assets/hero.png)

## Try it (no API key, no display needed)

```bash
git clone https://github.com/vipulgote1999/openskydive.git
cd openskydive
python3 -m openskydive --demo
```

The demo runs the whole loop headless on a synthetic desktop with the
deterministic mock planner: text instruction → voice-mode instruction →
risky action denied → simulated user takeover → Esc-Esc stop check.

## Run it for real on Linux

```bash
# X11 (install xdotool + a screenshot tool such as scrot/maim):
python3 -m openskydive --instruction "open editor, circle the save button and type hello"

# With your own OpenAI-compatible model endpoint:
OPENAI_API_KEY=... OPENAI_MODEL=... \
  python3 -m openskydive --backend openai-compatible --instruction "click Apply"

# Interactive REPL (also: /voice /speed 2 /stop /resume /quit; lines typed while running steer the task):
python3 -m openskydive

# GUI control window (instruction entry, Run/Stop, cursor speed; needs tkinter + DISPLAY):
python3 -m openskydive --gui

# Or install as a command:
python3 -m pip install -e .    # provides `openskydive`
cp openskydive.desktop ~/.local/share/applications/   # optional: desktop-menu launch icon
cp assets/openskydive-icon.png ~/.local/share/icons/hicolor/512x512/apps/openskydive.png  # app icon
```

Headless automation / CI: always use `--display-backend synthetic` and
`--backend mock` (or `--demo`). `--display-backend auto` picks Wayland →
X11 → synthetic and tells you which it chose.

| Backend | What |
|---|---|
| frames/input `synthetic` | Generated desktop + simulated pointer — no display, no key, fully testable |
| `x11` | Capture in-process via libX11 `XGetImage` (scrot/maim/import fallback; `OPENSKYDIVE_X11_SCREEN=N` selects the monitor); input via `xdotool` (argv-only, no shell) |
| `wayland` | Capture via `grim` (wlroots; `OPENSKYDIVE_WAYLAND_OUTPUT` selects the output) or xdg-desktop-portal; input via `ydotool`/`wtype`/built-in wlvirtual+wlpointer (pure-Python virtual keyboard+pointer, multi-output aware) **only where the compositor permits** — never bypasses Wayland security, never falls through to X11 |
| provider `mock` | Deterministic keyword planner (default/demo) |
| provider `openai-compatible` | Any OpenAI-compatible `/chat/completions` endpoint, your key in `OPENAI_API_KEY` |
| provider `realtime-audio` | Experimental realtime-audio adapter (audio chunks → function-call actions; needs `websockets` + API key + `OPENSKYDIVE_REALTIME_URL`, fake-transport proven incl. audio session steps, chunk-source streaming + `--voice-audio-stream` CLI) |
| provider `fallback` | Tries configured real backends in order (OpenAI-compatible/Dexter), then mock — a failing backend never kills the step |
| provider `dexter` | Steelman Labs **Dexter-1 0.8B** (Apache-2.0) VLA manipulator server, spoken via its real binary `vla_protocol` — see [`docs/DEXTER.md`](docs/DEXTER.md); weights (4.4 GB) are never bundled, serve them with the upstream server (`pip install openskydive[dexter]` for the client deps) |

Voice: set `OPENSKYDIVE_STT_CMD` to your speech-to-text command
(e.g. whisper.cpp) and use `--voice` or `/voice` (or `--voice-stream` with
`OPENSKYDIVE_STT_STREAM_CMD` for partial transcripts + accumulating early steps);
speech output uses
`espeak`/`spd-say`/`flite` when present. Without them, voice degrades to
text events — it never crashes the session, and audio is never recorded
or retained by OpenSkydive.

## Safety & privacy (by design)

- **Stop instantly**: on-screen stop button (Tk overlay), **Esc Esc**,
  or toggling the session.
- **User always wins**: if you grab the mouse, the agent pauses until
  you resume it.
- **Confirmation before irreversible actions** (sending, deleting):
  denied by default; prompt on a TTY; `--auto-confirm-risky` is an
  explicit opt-in.
- **Blocked always**: destructive shell patterns (`rm -rf /`, `curl|sh`,
  `sudo shutdown`, credential strings…) can never execute.
- Every executed action records a deterministic risk score (0–100; IP-literal transfers and credential+transfer score 70, command substitution 60) in
  its event record / `--events-json` export (type/key actions also
  carry a seed-trained naive-Bayes (word+bigram+trigram+4gram+5gram+6gram+7gram+8gram+9gram+10gram+11gram+12gram+13gram+14gram+15gram) `ml=` probability).
- **No retention**: screen frames and mic audio are never written by
  default (latest frame only, in memory). `--retain-frames` is opt-in.
  Real backends refuse automatic permanent deletion entirely.
- Cursor speed is adjustable: `--cursor-speed 0.25` (easy to follow) to
  `4` (fast). Speed tiers: `--tier fastest` presets a 15 fps feed (vs 5);
  `--usage-limit-s N` caps cumulative session seconds (stops with
  `usage-limit`) — local analogues of Skydive's tiers/plan limits, not
  subscription metering. `--toggle-shortcut` adds a global Ctrl+Shift+O
  stop/resume toggle while an instruction runs.
- Overlay colours/size can be changed by asking (“make the background
  blue and the text bigger”) or with REPL `/overlay bg=... fg=... size=...`.
- On Wayland, overlay uses a native layer-shell surface (gtk-layer-shell)
  when available, else desktop notifications via `notify-send`.
- `--announce` speaks each executed action (hands-free operation; needs a
  TTS tool such as espeak, otherwise text-only events).

## Honest gaps (see SPEC.md for the full matrix)

- Realtime audio-token streaming and speculative “starts while you are
  still talking” behaviour: **not implemented** (provider-dependent).
  The frame feed is continuous locally, and OpenAI-compatible planning
  sends the recent frame *sequence* with timestamps per request
  (`plan_stream`); it is not token-level live video into the model
  while an action executes.
- No ChatGPT-style in-app entry point: launch is the `openskydive`
  command / `openskydive.desktop` icon, and the global toggle shortcut
  (`--toggle-shortcut`, Ctrl+Shift+O) is X11-only.
- Live Dexter-1 inference: verified 2026-12-16 on this host (RTX 3050
  6 GB — upstream server on `cuda:0`, ~300 ms/model call; predicted
  actions executed on the synthetic backend, real-frame plan verified
  without executing). See `docs/DEXTER.md`.
- Tk overlay: live-verified under Xvfb (draw changes the screenshot;
  stop button fires). Physical xdotool click dispatch could not be
  observed under Termux Xvfb (widget-invoke verified instead), and a
  global X11 keyboard grab (XRecord) is not implemented — Esc-Esc works
  in the focused terminal via the key watcher.
- Wayland is live-verified under headless sway (grim capture + wtype
  typing into foot; tools built from source — `docs/BUILDING-TOOLS.md`,
  gated tests `tests/test_live_wayland.py`). Interactive portal consent
  dialogs remain partial; the `ydotool` path is unproven (`/dev/uinput`
  denied in Termux). X11 is likewise live-verified (`tests/test_live_x11.py`).
- No speed/accuracy benchmark claims are made (OpenAI's 17–26× and
  OSWorld numbers are *their* model's, per `SPEC.md` E6).

## Prior art & credits

- OpenAI — *Meet Skydive* public spec (the target behaviour).
- [`saadkamal/opensky`](https://github.com/saadkamal/opensky) (MIT) —
  an earlier experimental Skydive alternative for macOS/Windows/Linux.
  Evaluated in [`docs/UPSTREAM.md`](docs/UPSTREAM.md); OpenSkydive
  adopts its proven Linux *patterns* (argv-only input, stdin typing,
  no Wayland→X11 fallthrough) with credit, independently implemented.
  No code was copied.
- Steelman Labs — [Dexter-1 0.8B](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B)
  (Apache-2.0) and the `dexter` server/client; optional backend only,
  no weights or code included.

## Benchmarks

```bash
make benchmark   # local task+latency suite (synthetic/mock + fixture-server HTTP latency; recorded in docs/BENCHMARKS.md)
python3 scripts/benchmark.py --reaction   # dot-reaction harness vs the eval-video 278/178 ms targets (local pipeline only)
python3 scripts/benchmark.py --live   # real X11 desktop tasks (DISPLAY + xdotool/scrot/xterm)
python3 scripts/benchmark.py --live-wayland   # real Wayland tasks (sway + grim/wtype/foot)
python3 scripts/replay_events.py <events.jsonl>   # deterministic replay incl. denied/blocked (+args) comparison (synthetic/mock)
```

Local regression harness only — not an OSWorld/GPT-class claim (see SPEC F14).

## Development

```bash
make test    # python3 -m unittest discover -s tests -v  (headless, stdlib only)
make demo
```

Commits are small and atomic (one concern each) so any change can be
reverted independently with `git revert <sha>`. A ready-to-activate
GitHub Actions workflow is in `docs/ci/tests.yml.example` (the pushing
token lacked the `workflow` scope; move it to
`.github/workflows/tests.yml` once granted).

## License

MIT — see [`LICENSE`](LICENSE).
