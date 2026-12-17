<div align="center">

# OpenSkydive

**A clean-room, Linux-first computer-use agent.**  
**Tell it what to do. Watch it happen — on your real desktop.**

[![License: MIT](https://img.shields.io/badge/license-MIT-071a31.svg)](LICENSE)
[![Python ≥ 3.10](https://img.shields.io/badge/python-%E2%89%A53.10-8db3ec.svg)](#quick-start)
[![Runtime: stdlib only](https://img.shields.io/badge/runtime-stdlib%20only-1fa971.svg)](#quick-start)
[![Tests: 1,452 passing](https://img.shields.io/badge/tests-1%2C452%20passing-1fa971.svg)](#development)
[![Linux-first](https://img.shields.io/badge/platform-Linux-ff6233.svg)](#run-it-for-real)
[![Not affiliated with OpenAI](https://img.shields.io/badge/not%20affiliated%20with-OpenAI-5f6d77.svg)](SPEC.md)

[Watch the intro](#watch-the-50-second-intro) · [Quick start](#quick-start) · [Capabilities](#what-you-get) · [Real results](#real-desktop-runs) · [How it works](#how-it-works) · [Docs](#documentation)

</div>

## Watch the 50-second intro

<p align="center">
  <a href="assets/openskydive-intro.mp4">
    <img src="assets/openskydive-intro-poster.png" alt="OpenSkydive product intro — click to play the 50-second video" width="100%" />
  </a>
</p>

<p align="center">
  <a href="assets/openskydive-intro.mp4"><b>▶ Play the 50-second intro (MP4, 8.1 MB)</b></a>
  <br />
  <sub>Silent · 1920×1080 · real desktop captures + measured local numbers. Every number is labelled as local/harness or model-specific — no OSWorld or live-LLM claims.</sub>
</p>

**OpenSkydive** puts an agent between you and your Linux desktop: say it or type it, and it watches the screen as a continuous frame stream, plans, checks safety, clicks/types/draws through real apps, verifies the result, and gets out of the way when you take over.

> **Not affiliated with OpenAI.** OpenSkydive is a clean-room, Linux-first digital twin of the behaviour OpenAI describes in [*Meet Skydive*](https://openai.com/index/meet-skydive/). It is built from that public description only — see [`SPEC.md`](SPEC.md) for the F1–F17 parity matrix and evidence ledger. **Python ≥ 3.10, standard library only at runtime** — nothing to pre-download, install, or GPU-provision.

## What you get

- **Tell it by text or voice.** Type an instruction, push `Ctrl+Space` to talk, stream partial transcripts, or steer a running task mid-plan and mid-action.
- **Sees the screen, acts in real apps.** Continuous latest-only frame stream (X11 native `libX11`, Wayland `grim` or portal); guarded clicks, typing, drags, scrolling, app launches and on-screen annotations.
- **Fast where it counts.** Instant local commands skip the planner; local models stay responsive (`d1-Omni-2B` ~0.2 s warm step; `Dexter-1 0.8B` ~0.3 s/call on an RTX 3050); the local pipeline measured a **22.9 ms** median reaction.
- **You stay in charge.** `Drive` / `Dry-run` / `Guide` modes, deny-by-default risky actions with an approval card, global `Esc Esc` stop, mouse-takeover pause, typed-line safety accumulator, secret redaction.
- **Private by default.** Frames and mic audio are never written to disk unless you opt in; the web Flight Deck binds loopback only and is hardened; `--private APP` captures just one app and fails closed.
- **Honest and testable.** A parity matrix with an evidence ledger, **1,452 tests** in the headless suite, and real desktop runs checked independently with window titles, screenshots and filesystem checks. Claims are labelled by source; gaps are listed plainly.

## See it work

### Web Flight Deck (`--gui`)

<p align="center">
  <img src="assets/screenshot-gui.png" alt="OpenSkydive web Flight Deck standing by" width="49%" />
  <img src="assets/screenshot-approval.png" alt="OpenSkydive web Flight Deck running with approval card and listening strip" width="49%" />
</p>

*The only control UI (`--gui`): a React 19 + Vite Flight Deck served by the stdlib-only loopback HTTP/SSE server in `openskydive/webui.py` and opened in a Chrome/Chromium app window. Left: standing by. Right: a running task with the real approval card and listening strip (synthetic/mock capture). No Node or npm is needed at runtime. The legacy Tk control panel and xed side panel have been removed.*

### Transparent on-screen overlay

<p align="center">
  <img src="assets/screenshot-overlay.png" alt="OpenSkydive overlay circling a target with a caption and stop button" width="72%" />
</p>

*The Tk overlay circling a target (“Save”) with a caption and the stop button, over a real `xclock` window captured on Xvfb. On X11 the overlay is XShape-transparent: the desktop shows through except the drawn ring, text glyphs and button, and clicks pass through elsewhere (live-proven — see SPEC F5). On Wayland it uses a `gtk-layer-shell` surface when available.*

### Headless demo — real terminal output

```text
$ python3 -m openskydive --demo
OpenSkydive demo — headless synthetic desktop, mock provider, no API key.
[text] open editor, circle the save button and type hello
  perceived — frame seq=0 source=synthetic
  executed open_app app='editor' — risk=0
  perceived — frame seq=1 source=synthetic
  overlay annotate label='here' radius=28 x=160 y=100
  perceived — frame seq=2 source=synthetic
  executed type text='hello\n' — risk=0 ml=0.00
  perceived — frame seq=3 source=synthetic
  planner-done — planner returned no further actions
  => planned=3 executed=3 blocked=0 denied=0 stopped_by=- frames=4/4
DEMO OK
```

The full demo also exercises a voice-mode instruction, an unconfirmed risky `send_message` being denied, a simulated user takeover pausing the agent, and the Esc-Esc stop detector — all headless, no API key, no display.

## Quick start

```bash
git clone https://github.com/vipulgote1999/openskydive.git
cd openskydive
python3 -m openskydive --demo
```

Optional extras:

```bash
python3 -m pip install -e .                              # provides the `openskydive` command
python3 -m pip install -e '.[dexter]'                    # only for the optional Dexter client
cp openskydive.desktop ~/.local/share/applications/      # desktop-menu launch icon
cp assets/openskydive-icon.png ~/.local/share/icons/hicolor/512x512/apps/openskydive.png
```

The core has **zero third-party Python dependencies**. Real model servers, speech tools and desktop tools are opt-in.

## Run it for real on Linux

```bash
# X11 — install xdotool + a screenshot tool such as scrot/maim first:
python3 -m openskydive --instruction "open editor, circle the save button and type hello"

# Any OpenAI-compatible /chat/completions endpoint:
OPENAI_API_KEY=... OPENAI_MODEL=... \
  python3 -m openskydive --backend openai-compatible --instruction "click Apply"

# Planned hybrid — LLM plans the task once, Dexter re-grounds pointer steps live:
# (needs the upstream Dexter server — see docs/DEXTER.md)
python3 -m openskydive --backend planned --instruction "click the center of the screen"

# Local d1-Omni-2B pilot server (quantized GGUF — see docs/D1-OMNI.md):
OPENSKYDIVE_D1_URL=http://127.0.0.1:8000/v1/systemone \
  python3 -m openskydive --backend d1-omni --instruction "click the center of the screen"

# Interactive REPL: /voice /speed 2 /stop /resume /quit; typed lines steer a running task
python3 -m openskydive

# Web Flight Deck control UI (served locally; needs Chrome/Chromium + a display)
python3 -m openskydive --gui

# Control modes: drive (default), dry-run (preview only, no desktop input), guide (annotate/speak only)
python3 -m openskydive --mode dry-run --instruction "scroll down 2"
python3 -m openskydive --backend openai-compatible --mode guide --instruction "explain the screen"

# Instant commands are on by default; disable them to always call the planner
python3 -m openskydive --no-instant-commands --instruction "scroll down 2"

# Optional fast decider for voice addressing/intent (off by default; also OPENSKYDIVE_DECIDER)
# specs: off | local | openai-compatible[:model] | ollaya[:model]
python3 -m openskydive --voice-stream --decider local

# Optional completion verification (off by default; also OPENSKYDIVE_VERIFIER)
# specs: off | heuristic | local | openai-compatible[:model] | ollaya[:model]
python3 -m openskydive --verify heuristic --instruction "click at 42,77"
python3 -m openskydive --verify openai-compatible --max-re-verifications 2 --instruction "click Apply"
```

Headless automation and CI should always pass `--display-backend synthetic` and `--backend mock` (or just `--demo`). `--display-backend auto` picks Wayland → X11 → synthetic and prints which one it chose.

### What you need

| Piece | Requirements |
|---|---|
| Runtime | Python ≥ 3.10, Linux. Core runtime is standard library only. |
| X11 | In-process `libX11` capture; `xdotool` for argv-only input; a screenshot fallback such as `scrot`/`maim`; `tkinter` for the transparent overlay. `OPENSKYDIVE_X11_SCREEN=N` selects a monitor. |
| Wayland | `grim` (wlroots; `OPENSKYDIVE_WAYLAND_OUTPUT`) or xdg-desktop-portal capture; input via `wtype`/`ydotool`/built-in pure-Python `wlvirtual`+`wlpointer` **only where the compositor permits** — never bypasses Wayland security, never falls through to X11. Optional `gtk-layer-shell` + `notify-send` for overlays. |
| Web Flight Deck | Chrome/Chromium (opens as a chromeless `--app=` window); the frontend bundle is prebuilt in `openskydive/webui/static/`. |
| Voice (optional) | A recorder (`OPENSKYDIVE_RECORD_CMD` or `arecord`) plus local speech-to-text. When `OPENSKYDIVE_STT_CMD` is unset, CLI/overlay auto-select the local **Hex** CLI's Parakeet Unified English model; GUI uses `OPENSKYDIVE_GUI_STT=hex|whisper|auto` (default `auto`: Hex, falling back to in-process faster-whisper). Models are external, never bundled; temp WAVs are deleted. Speech output uses `espeak`/`spd-say`/`flite` when present. See [`docs/LOCAL-STT.md`](docs/LOCAL-STT.md). |
| Models (optional) | `mock` is built in. `openai-compatible` uses your endpoint/key; `dexter` needs the upstream server + 4.4 GB weights; `d1-omni` needs a local quantized-GGUF server. No weights are bundled. |

### Backends

| Backend | What it is |
|---|---|
| frames/input `synthetic` | Generated desktop + simulated pointer — no display, no key, fully testable |
| frames/input `x11` | Capture in-process via `libX11` `XGetImage` (`scrot`/`maim`/`import` fallback); input via `xdotool` (argv-only, no shell) |
| frames/input `wayland` | Capture via `grim` or xdg-desktop-portal; input via `ydotool`/`wtype`/built-in virtual keyboard+pointer where compositor-permitted |
| provider `mock` | Deterministic keyword planner (default/demo) |
| provider `openai-compatible` | Any OpenAI-compatible `/chat/completions` endpoint (`OPENAI_API_KEY`) |
| provider `dexter` | Steelman Labs **Dexter-1 0.8B** (Apache-2.0) VLA manipulator server over its real `vla_protocol` — see [`docs/DEXTER.md`](docs/DEXTER.md) |
| provider `hybrid` | Dexter-first realtime routing: local VLA gestures execute immediately while semantic steps go to a chat LLM; a failing leg degrades to the other |
| provider `planned` | Chat LLM plans the complete task **once**; Dexter re-grounds each pointer step live on the fresh frame — one LLM call per task |
| provider `d1-omni` | LiquidAI **d1-Omni-2B** single-pass decision model (text+image+audio in → typed answers/boxes out) via a local server at `OPENSKYDIVE_D1_URL`; clicks use a 3×3 grid — see [`docs/D1-OMNI.md`](docs/D1-OMNI.md) |
| provider `fallback` | Tries configured real backends in order, then mock; a failing backend never kills the step |
| provider `realtime-audio` | Experimental realtime-audio adapter (audio chunks → function-call actions; needs `websockets`, an API key, and `OPENSKYDIVE_REALTIME_URL`; fake-transport proven, real endpoint unverified) |

## Real desktop runs

These are individual verified runs on a real Linux desktop (Chrome/Gmail/YouTube/Maps, xed, Nemo, Calculator, LibreOffice Writer, Excalidraw), checked independently against window titles, screenshots or filesystem content — **not a benchmark score**. Full evidence, including defects found and fixed, is in [`docs/REALWORLD-TESTS-2026-12-17.md`](docs/REALWORLD-TESTS-2026-12-17.md).

| Task | Verifier | Independent check |
|---|---|---|
| Wikipedia — open “Alan Turing” | D1 verified 0.82 | Window title + screenshot MATCH |
| YouTube — play first “lofi hip hop” video | D1 verified 0.61 | Title + frames advance MATCH |
| Gmail — compose draft, **do not send** | D1 verified 0.71 | Recipient/subject/body shown, still draft MATCH |
| Gmail — search & open “Proton Verification Code” | LLM verified 0.95 | Correct email reading pane MATCH |
| Nemo — create folder “OpenSkydive Test Folder” | LLM verified 0.95 | `ls -ld` + screenshot MATCH |
| Calculator — `123 * 45` → `5535` | D1 verified 0.74 (6 s) | Screenshot MATCH |
| Google Maps — search “Pune” | D1 verified 0.94 (10 s) | Title + map/place card MATCH |
| xed — type & save `/tmp/.../real27-note.txt` | D1 false-negative 0.34 → LLM verified 0.95 | File exists, 31 B, content matches MATCH |
| LibreOffice Writer — type a line | D1 verified 0.84 | Window title + screenshot MATCH |
| Calculator — `17.5 * 4` → `70` | D1 verified 0.83 | Screenshot MATCH |
| Excalidraw — draw transformer architecture | LLM verified 0.95 (D1 floor rejected low probability) | 45 actions; title, 4 blocks, 3 arrows MATCH |

`D1` = local Ollaya `d1:3b-vision` verifier; `LLM` = an OpenAI-compatible vision verifier used for escalation. Later same-day runs also verified routine save/replay, parameterized recipe reuse, per-app notes and private capture; a live spoken-microphone test produced a real transcript but exposed a provenance false-positive that is now guarded (see the real-world log).

### Measured locally (honest numbers)

Fresh local runs on 2026-12-17 from [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md), [`docs/SPEED-OPTIMIZATION.md`](docs/SPEED-OPTIMIZATION.md), [`docs/DEXTER.md`](docs/DEXTER.md) and [`docs/D1-OMNI.md`](docs/D1-OMNI.md). **These are this implementation's numbers — not OSWorld and not OpenAI's claims.**

| What | Measured result |
|---|---|
| Local task harness (synthetic desktop, mock planner) | `open-and-type` **68 ms**, `click-coords` **41 ms**, `circle-and-type` **41 ms**, `risky-denied` **21 ms** — all pass |
| Dot-reaction harness (local pipeline, pixel-scan planner) | **22.9 ms** median reaction, **2,621 clicks/min** (20/20; cursor speed 1.0, fps 50) — shape comparison to OpenAI's eval-video targets, not a model-latency claim |
| `d1-Omni-2B` local quantized GGUF (RTX 3050 6 GB) | Warm medians: text **35.5 ms**, image grid **164.5 ms**, audio **45.9 ms**, image+audio **177.9 ms**; warm click step **186 ms**; server VRAM 1,605 MiB |
| `Dexter-1 0.8B` local VLA (RTX 3050 6 GB) | **~300 ms/model call**, ~2.3 GB VRAM; a real 1920×1080 frame produced an exact centre-click plan |
| Planned hybrid (`--backend planned`) | **1 LLM call per task**; open/circle/type completed in **54 s** live |
| Scored harness (`--scored`) | **6/6** local mock/fixture tasks pass exact ordered-sequence criteria; the same tasks live against a hosted LLM scored **0/7 exact** on the first run and **0/5 exact** post-fix — recorded, not hidden |

Provider caches store bounded, content-digest-keyed encoded bytes (no `Frame` references), are cleared at task end, and never change the no-retention default.

## How it works

```text
   ┌──────────────┐  frames      ┌────────────────────┐  instruction   ┌───────────────┐
   │ frame sources │ ───────────▶ │ AgentSession loop  │ ◀───────────── │ you: text/voice│
   │ synthetic ·   │  latest-only │ perceive → plan →  │   REPL · GUI · │ steering lines │
   │ X11 · Wayland │  buffer      │ guard → act →      │   Web Flight   └───────────────┘
   │ portal        │              │ re-perceive        │   Deck
   └──────────────┘              └─────────┬──────────┘
                                           │ actions (risk-scored)
        ┌──────────────────────────────────▼──────────────────────────────────┐
        │ providers (planners): mock · openai-compatible · dexter · d1-omni · │
        │ hybrid · planned · fallback · realtime-audio                       │
        └────────────────────────────────────────────────────────────────────┘
   actions ─▶ safety guard (block / deny-pending-review / confirm)
           ─▶ input backends (synthetic · xdotool X11 · Wayland tools)
   side channels: overlay annotations+captions · guidance cards · cursor overlay ·
                  spoken announcements · event log (--events-json) · replay
```

A producer thread streams frames continuously into a latest-only buffer. Each step takes the newest frame(s), asks the provider for actions (chat providers receive a *sequence* of recent frames with timestamps via `plan_stream`; Dexter receives newest + 200 ms-earlier frames), runs every action past the safety guard, executes it, then waits for a newer frame before re-planning. Steering, stop, and user takeover preempt between steps, during execution pacing, and — with interruptible plans (the default) — even while a slow plan is still in flight. Every executed action lands in the event log with its risk score, ready for `--events-json` export or deterministic replay.

## Capability notes

- **Instant local commands** (`openskydive/instant.py`): simple commands — scroll, click/right/double-click, quoted/guarded type, `press` chords, `open <app>`, `undo`, and 15-second `again`/`a little more` — match locally before any planner call. They still pass through the safety guard, mode handling and executor; `--no-instant-commands` disables them.
- **Control modes** (`--mode drive|dry-run|guide`, and the Flight Deck switch while idle): **Drive** uses real input; **Dry-run** plans and records `would_execute` previews without desktop input; **Guide** annotates and speaks only and refuses acting commands with `guide-refused`.
- **Risky-action approval**: risky actions are denied by default. In the web GUI they become an accessible browser approval card (`/api/confirm`) with a 30 s auto-deny timeout; Stop permanently denies pending approvals and rejects late/concurrent confirms (race-tested). `--auto-confirm-risky` is the explicit opt-in.
- **Completion verification** (`openskydive/verify.py`, optional, default off): `--verify off|heuristic|local|openai-compatible[:model]|ollaya[:model]` checks a planner's completion claim before accepting it. Rejected claims retry with verifier feedback up to `--max-re-verifications N` (default 2; 0 = one attempt); exhaustion stops with `stopped_by=unverified`. Ollaya `d1:3b-vision` requires a completed-state probability floor and escalates rejections to the configured LLM verifier; a deterministic creation-provenance guard rejects navigation-only “completion” of creation tasks. A screenshot is sent only when a screenshot verifier is configured.
- **Voice pipeline**: local Hex Parakeet Unified English by default, streaming partials (`--voice-stream`), energy VAD + early transcription, temporary WAVs deleted on completion/failure/timeout, bounded retries on `busy`, and fail-open redacted warnings. Optional fast decider (`--decider off|local|openai-compatible[:model]|ollaya[:model]`, also `OPENSKYDIVE_DECIDER`) gates `--voice-stream` addressing/intent only — not the main planner.
- **Recipes, routines and app notes**: verified successful tasks can be learned as coordinate-free recipes (exact + parameterized, 0600 file, reused without a planner call); named routines can be saved and replayed through the normal safety/verifier (`--routine-save` / `--routine-run`); per-app notes (`--app-note APP=TEXT`, active app only, capped, stored 0600) are injected into planner hints. All are sanitized and refuse risky/secret steps.
- **Long-session hygiene**: context compaction replaces older turns with a redacted summary when approaching the context window; `StreamGuard` reassembles positioned text deltas in order and flags gaps/divergence.
- **Privacy & capture gates**: `--private APP|pid:N` binds X11 capture to one app instance (fail-closed, no fullscreen fallback); `--exclude-app` and `--display` refuse rather than silently capture the wrong scope; `FrameHoldGate` discards pre-hold frames across recovery.
- **Overlays & announcements**: transparent Tk XShape overlay on X11 (click-through outside drawn shapes, on-screen stop button), Wayland `gtk-layer-shell` surface or notifications, optional system-wide stateful cursor overlay, separate click-through guidance cards, and `--announce` speech of each executed action.
- **Speed, tiers and controls**: `--cursor-speed 0.25–4`, `--tier fastest` (15 fps feed vs 5), `--usage-limit-s N` cumulative session budget (local analogues of Skydive's tiers/plan limits, not subscription metering), and `--toggle-shortcut` (Ctrl+Shift+O stop/resume on X11).

## Safety & privacy (by design)

- **Stop instantly**: on-screen stop button, **Esc Esc** (global X11 grab, even unfocused), or the session toggle (`--toggle-shortcut`); in the web UI `Stop` is race-safe with pending approvals.
- **User always wins**: grab the mouse and the agent pauses until you resume it (or auto-resumes after `--takeover-auto-resume` seconds of pointer idle). Steering mid-task redirects or abandons work, including in-flight plans.
- **Safety/parser hardening**: risky actions are denied by default pending review; typed lines are accumulated and re-checked on Return (catching split commands like `r` + `m -rf /tmp/x`); shell deny rules cover remote-script pipelines/separators/substitutions, forced recursive `rm` spellings, and backslash-newline continuations; credential/URL/IP transfer rules and command substitution carry higher risk scores. Every action records a deterministic risk score (0–100) plus a seed-trained naive-Bayes `ml=` probability on type/key events (a small toy scorer, not a production classifier).
- **Web UI hardening**: HTTP/SSE server binds loopback only, validates `Host`/`Origin`, requires `application/json` on POST, caps bodies at 64 KiB, rejects chunked `Transfer-Encoding` and non-finite JSON constants, and strictly validates field types. Approval card is a modal `role="alertdialog"` with focus trap/restore, keyboard/Escape deny, and countdown announcements.
- **Secret-safe errors**: configured API keys/tokens, `Authorization` headers, URL credentials and token-shaped strings are redacted from provider/verifier/decider/STT error messages (`openskydive/redact.py`), and errors are bounded.
- **Replay validation**: `replay.py` reports line-numbered malformed JSON, field-type and non-finite-argument errors with path diagnostics and structured exit codes in `scripts/replay_events.py`.
- **No retention by default**: screen frames and mic audio are kept only in memory (latest frame) and never written unless you opt in with `--retain-frames`; temp capture/audio files are deleted; real backends refuse automatic permanent deletion entirely. Overlay colours/size can be changed by asking or with REPL `/overlay bg=... fg=... size=...`.

## Honest gaps (see [`SPEC.md`](SPEC.md) for the full matrix)

- **Live video into the model is partial**: the local frame feed is continuous, and `plan_stream` sends the recent frame *sequence* with timestamps per request, but it is not token-level live video while an action executes. Speculative “starts while you are still talking” beyond verb+object partials is provider-dependent; realtime audio-token streaming is experimental and unverified against a real service.
- **Wayland** is live-verified under headless sway (grim capture + wtype typing; gated tests in `tests/test_live_wayland.py`). Interactive portal consent dialogs remain partial; the `ydotool` path is unproven on this host. X11 is live-verified too (`tests/test_live_x11.py`).
- **Local models have real limits**: Dexter-1 needs a separate 4.4 GB weights download + upstream server, grounds pointer gestures only, and in closed loop on static screens can drift/repeat; `d1-Omni` clicks a 3×3 grid (~⅓-screen precision) and once missed a small desktop icon in a pilot run. Both are optional; no weights are bundled.
- **Open-ended drawing is still approximate**: a deterministic Excalidraw transformer-diagram fast path works (45 actions, screenshot-verified), but earlier open-ended attempts missed arrows/title and the verifier correctly refused completion. Live LLM planning is seconds-scale and sequence-noisy in the scored harness.
- **No vendor speed/OSWorld claims**: OpenAI's 17–26× and OSWorld numbers are recorded as *their* claims (`SPEC.md` E6); local synthetic/mock/fake-transport numbers above are harness-only. The local pipeline is fast; real model latency still dominates wall time.
- **Freefall comparison gaps** ([`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md)): no background app-targeted-input mode, no native line-streaming planner dispatch beyond `StreamGuard`/compaction ports, decider use only in the voice gate, no bundled VAD/early-transcription model catalog (optional external local STT exists), and no bundled routines/tasks/app-notes sync beyond the local stores listed above. MCP server support is intentionally deferred/ignored; macOS/Windows are out of scope.

## Documentation

- [`SPEC.md`](SPEC.md) — F1–F17 parity matrix + E1–E9 evidence ledger: what Skydive does, what we do, what is measured vs unknown.
- [`CHANGELOG.md`](CHANGELOG.md) — grouped release/change history (current version 0.3.3).
- [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) — every recorded run: latencies, speed/STT summaries, live desktop attempts (including failures), loop notes.
- [`docs/SPEED-OPTIMIZATION.md`](docs/SPEED-OPTIMIZATION.md) — profiling/speed pass, before/after measurements, tradeoffs and remaining plan.
- [`docs/REALWORLD-TESTS-2026-12-17.md`](docs/REALWORLD-TESTS-2026-12-17.md) — real-desktop task matrix, defects found/fixed, independent evidence, remaining gaps.
- [`docs/LOCAL-STT.md`](docs/LOCAL-STT.md) — local Hex Parakeet STT integration, fallback, privacy and timings.
- [`docs/OLLAYA.md`](docs/OLLAYA.md) — typed Ollaya decision backend and live verification status.
- [`docs/DEXTER.md`](docs/DEXTER.md) — Dexter-1 server setup, `vla_protocol` flow, measured RTX 3050 results.
- [`docs/D1-OMNI.md`](docs/D1-OMNI.md) — d1-Omni-2B quantized serving guide and pilot measurements.
- [`web/README.md`](web/README.md) — Flight Deck frontend architecture, API/SSE contract, validation, dev/build commands.
- [`docs/UI-REDESIGN-SPEC.md`](docs/UI-REDESIGN-SPEC.md) — “Daylight Flight Deck” design system and accessibility contract.
- [`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md) · [`docs/FREEFALL-PARITY-PLAN-2026-12-17.md`](docs/FREEFALL-PARITY-PLAN-2026-12-17.md) · [`docs/FREEFALL-OPEN-PRS.md`](docs/FREEFALL-OPEN-PRS.md) — Freefall feature comparison, PR triage and parity plan.
- [`docs/GHIDRA-FREEFALL.md`](docs/GHIDRA-FREEFALL.md) — static Ghidra analysis of the Freefall v0.2.0 Linux client.
- [`docs/MODEL-RESEARCH-2026-12-16.md`](docs/MODEL-RESEARCH-2026-12-16.md) — small open model research (evidence for Dexter/d1-Omni choices).
- [`docs/PARITY-AUDIT-2026-12-16.md`](docs/PARITY-AUDIT-2026-12-16.md) — audit that corrected SPEC overstatements (F1/F5/F10).
- [`docs/ROADMAP.md`](docs/ROADMAP.md) — loop-by-loop progress notes.
- [`docs/TESTING-LINUX-MINT.md`](docs/TESTING-LINUX-MINT.md) — testing plan for a Linux Mint desktop.
- [`docs/UPSTREAM.md`](docs/UPSTREAM.md) — prior-art evaluation (opensky) and adopted patterns.
- [`docs/BUILDING-TOOLS.md`](docs/BUILDING-TOOLS.md) — building Wayland tools (sway/grim/wtype/foot) from source for live tests.

## Prior art & credits

- **OpenAI** — [*Meet Skydive*](https://openai.com/index/meet-skydive/) public description (the target behaviour; not affiliated, no code or models used).
- **[saadkamal/opensky](https://github.com/saadkamal/opensky)** (MIT) — an earlier experimental Skydive alternative for macOS/Windows/Linux. Evaluated in [`docs/UPSTREAM.md`](docs/UPSTREAM.md); OpenSkydive adopts proven Linux *patterns* (argv-only input, stdin typing, no Wayland→X11 fallthrough) with credit, independently implemented. No code was copied.
- **Freefall** — clean-room feature/architecture comparison and open-PR research (see docs above); no code or assets copied.
- **Steelman Labs** — [Dexter-1 0.8B](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B) (Apache-2.0) and the `dexter` server/client; optional backend only, no weights or code included.
- **LiquidAI** — [d1-Omni-2B](https://huggingface.co/LiquidAI/d1-Omni-2B) (LFM Open License v1.0) single-pass decision model; optional pilot backend via a local quantized server, no weights included.

## Development

```bash
make test       # python3 -m unittest discover -s tests -v  (headless, stdlib only)
make demo       # python3 -m openskydive --demo
make benchmark  # local task+latency suite (recorded in docs/BENCHMARKS.md)
python3 scripts/benchmark.py --scored       # six OSWorld-style tasks, exact action-sequence criteria (local 6/6)
python3 scripts/benchmark.py --reaction     # dot-reaction harness (local pipeline only)
python3 scripts/benchmark.py --live         # real X11 desktop tasks (DISPLAY + xdotool/scrot/xterm)
python3 scripts/benchmark.py --live-wayland # real Wayland tasks (sway + grim/wtype/foot)
python3 scripts/replay_events.py <events.jsonl>  # deterministic replay incl. denied/blocked comparison
```

Latest local headless run (2026-12-17, `env -u DISPLAY -u WAYLAND_DISPLAY ... python3 -m unittest discover -s tests -q`): **1,452 tests OK (skipped=72)** — display- and tool-gated tests skip cleanly when headless.

The frontend lives in `web/` (React 19 + TypeScript + Vite) and builds into `openskydive/webui/static/`; run `cd web && npm run build` after changing `web/src/**`. The web Flight Deck is the only control UI. A ready-to-activate GitHub Actions workflow is in `docs/ci/tests.yml.example` (move it to `.github/workflows/tests.yml` once the token has `workflow` scope). History is kept in small atomic commits so any change can be reverted independently with `git revert <sha>`.

## License

MIT — see [`LICENSE`](LICENSE).
