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
*Illustration (generated art). Real captures and measured results below.*

## What we're building — and why

Skydive's pitch is a new layer between you and the computer: instead of
learning every app's menus, you *tell* the machine what you want (by
voice or text) and watch it perceive the screen, move, click, type and
navigates apps in real time — with on-screen annotations showing what it
is doing, and you able to interrupt at any moment.

OpenSkydive asks: **what does that experience look like on Linux, built
in the open?** Concretely:

- **Parity target, honestly tracked.** [`SPEC.md`](SPEC.md) distils
  OpenAI's public page into behaviours F1–F17 (continuous live feed,
  voice+text instruction, start-while-you-talk, real-time action,
  overlay annotation, speed tiers, privacy, …) and records each one's
  OpenSkydive status as *done / partial / not-done* with measured
  evidence (E-ledger). Unknowns stay unknown (E5); vendor speed numbers
  (17–26×, OSWorld) are recorded as *their* claims, never ours (E6).
- **Linux-first, security-respecting.** X11 capture in-process via
  libX11, Wayland via `grim`/portal + virtual input — never bypassing
  Wayland compositor security, never silently falling through
  Wayland→X11. Input is argv-only (no shell), text goes via stdin.
- **User always wins.** Grab the mouse and the agent pauses; Esc Esc,
  the on-screen stop button, or the session toggle stops it instantly;
  steering mid-task (even mid-plan, mid-action) redirects or abandons
  work. Risky actions (send/delete) are denied by default.
- **Private by default.** Screen frames and mic audio are never written
  to disk unless you explicitly opt in (`--retain-frames`); nothing is
  uploaded except to a model/verifier endpoint *you* configure (the
  screenshot verifier only sends an image when `--verify` is enabled).
- **Model-agnostic loop.** The perceive→plan→guard→act loop is the
  product; the planner is swappable — offline mock for demos/tests,
  any OpenAI-compatible LLM, local Dexter-1 VLA, a d1-Omni pilot, or
  hybrids that combine one LLM plan with per-step local grounding.
- **Standard library only.** A clean clone runs anywhere with nothing
  to pre-download, install, or GPU-provision (real model servers are
  optional opt-ins).

## See it work

### Control window (`--gui`)

![OpenSkydive control window](assets/screenshot-gui.png)
*The web Flight Deck control UI (`--gui`) — live conversation and action
timeline, Presence Orb, Drive/Dry-run/Guide mode switch, risky-action
approval card, cursor speed and listening strip. The backing session in
this capture is synthetic/mock.*

The default `--gui` is the **web Flight Deck**: a React/Vite frontend
(`web/`) with a locally bundled static build, served by the stdlib-only
HTTP/SSE server in `openskydive/webui.py` on `127.0.0.1` and opened in a
Chromium/Chrome app window (`--app=`). It shows the live
conversation/action timeline, a state-reactive Presence Orb, a
Drive/Dry-run/Guide mode switch, an approval card for risky actions,
cursor speed control, and a voice/listening strip. `--gui-backend tk`
keeps the legacy Tk panel. See [`web/README.md`](web/README.md) for
frontend development and building; no Node or npm is needed at runtime.

### On-screen annotation overlay

![Tk overlay annotating a target](assets/screenshot-overlay.png)
*The Tk overlay circling a target (“Save”) with a caption and the stop
button, over a real xclock window — captured live on Xvfb. On X11 the
overlay is XShape-transparent: the desktop shows through everywhere
except the drawn ring, text glyphs and button, and clicks pass through
outside them (live-proven, see SPEC F5).*

### Headless demo (real terminal output)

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

The full demo also exercises a voice-mode instruction, an unconfirmed
risky `send_message` being denied, a simulated user takeover pausing the
agent, and the Esc-Esc stop detector — all headless, no API key, no
display.

## Measured live results (this host)

Local measurements on the development host (RTX 3050 6 GB, 2026-12-16),
recorded in [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) and
[`SPEC.md`](SPEC.md). These are *this implementation's* numbers — not
OSWorld, not Skydive, not vendor claims:

| What | Measured result |
|---|---|
| Dexter-1 0.8B local VLA (`--backend dexter`) | ~300 ms/model call, ~2.3 GB VRAM on the RTX 3050; a real 1920×1080 frame produced an exact centre click plan (`docs/DEXTER.md`) |
| d1-Omni-2B pilot, quantized GGUF (`--backend d1-omni`) | Warm medians: text 35 ms / image 164 ms / audio 46 ms; real-desktop clicks ~0.3 s/step, native audio path 0.22 s (`docs/D1-OMNI.md`) |
| Planned hybrid (`--backend planned`) | 1 LLM call per task; the LLM plans once and Dexter re-grounds every pointer step live — open/circle/type completed in 54 s |
| LibreOffice Calc, real desktop | Data entered exactly; the verified save-dialog flow (detect → type filename → Alt+S → Enter → click → Tab+Space) completed the save — `scores.ods` created and content-checked |
| Excalidraw diagram, real desktop | A transformer-encoder diagram drawn via keyboard shortcuts and screenshot-verified after fixing sent-image coordinate space |
| Scored harness (`--scored`) | 6/6 local mock/fixture tasks pass exact ordered-sequence criteria; the same tasks live against a hosted LLM scored 0/7 exact on the first run and 0/5 exact on the post-fix rerun (wander/repeat-limit instead of stopping) — recorded honestly, not hidden (`docs/BENCHMARKS.md`) |
| Dot-reaction harness (`--reaction`) | Local perceive→plan→act median reduced from 52.7 ms to 22.5 ms by the 2026-12-16 speed pass (local zero-latency planner, not a model claim; ~6 ms at cursor speed 10) vs the eval-video 4656/278/178 ms targets — pipeline shape only; see [`docs/SPEED-OPTIMIZATION.md`](docs/SPEED-OPTIMIZATION.md) |

## How it works

```text
   ┌──────────────┐  frames      ┌────────────────────┐  instruction   ┌───────────────┐
   │ frame sources │ ───────────▶ │ AgentSession loop  │ ◀───────────── │ you: text/voice│
   │ synthetic ·   │  latest-only │ perceive → plan →  │   REPL · GUI · │ steering lines │
   │ X11 · Wayland │  buffer      │ guard → act →      │   GUI panel    └───────────────┘
   │ portal        │              │ re-perceive        │
   └──────────────┘              └─────────┬──────────┘
                                           │ actions (risk-scored)
        ┌──────────────────────────────────▼──────────────────────────────────┐
        │ providers (planners): mock · openai-compatible · dexter · d1-omni · │
        │ hybrid · planned · fallback · realtime-audio                       │
        └────────────────────────────────────────────────────────────────────┘
   actions ─▶ safety guard (block / deny-pending-review / confirm)
           ─▶ input backends (synthetic · xdotool X11 · Wayland tools)
   side channels: overlay annotations+captions · spoken announcements ·
                  event log (--events-json) · deterministic replay
```

A producer thread streams frames continuously into a latest-only buffer.
Each step takes the newest frame(s), asks the provider for actions
(chat providers receive a *sequence* of recent frames with timestamps
via `plan_stream`; Dexter receives newest + 200 ms-earlier frames), runs
every action past the safety guard, executes it, then waits for a newer
frame before re-planning. Steering, stop, and user takeover preempt
between steps, during execution pacing, and — with interruptible plans
(the default) — even while a slow plan is still in flight. Every
executed action lands in the event log with its risk score, ready for
`--events-json` export or deterministic replay.

## Freefall-inspired improvements

Inspired by a clean-room review of the open-source Freefall app (see
[`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md) for the feature
comparison and remaining gaps):

- **Instant local commands** (`openskydive/instant.py`): simple commands
  — scroll/pages, `click`/right/double-click, quoted/guarded `type`,
  `press` chords, `open <app>`, and 15-second `again`/`a little more`
  repeat — match locally before any planner call. They still pass
  through the same safety guard, mode handling, and input executor;
  `--no-instant-commands` disables matching.
- **Control modes** (`--mode drive|dry-run|guide`, also the web Flight
  Deck switch while idle): **Drive** (default) uses real input;
  **Dry-run** plans and records `would_execute` previews without sending
  desktop input (overlay/speech still appear); **Guide** annotates and
  speaks only and refuses acting commands with `guide-refused`.
  Prompt-based providers receive a matching prompt hint.
- **Risky-action approval card in the web UI**: when the web GUI is
  active, risky actions are sent to the browser as an approval request
  (`/api/confirm`) with an auto-deny timeout (30 s default). Stop is
  race-safe: it permanently denies pending approvals and rejects any
  late/concurrent confirm, covered by race tests. CLI/Tk confirmation
  behavior is unchanged (`--auto-confirm-risky` remains the explicit CLI
  opt-in).
- **Optional fast decision layer** (`openskydive/decide.py`):
  `--decider off|local|openai-compatible[:model]|ollaya[:model]` (or
  env `OPENSKYDIVE_DECIDER`) adds small typed decision questions
  (`addressed_to_agent`, `intent_complete`, `needs_replan`, and
  structured `risk`/`target`/`step_done` builders), with offline regex
  heuristics, a structured OpenAI-compatible JSON endpoint, or a local
  [Ollaya](https://ollaya.dev) typed decision daemon (`ollaya[:model]`,
  see [`docs/OLLAYA.md`](docs/OLLAYA.md)). The voice gate asks for both
  `addressed_to_agent` and `intent_complete` in one call, requires both
  probabilities to be valid and ≥ 0.5, caches successful verdicts per
  stream (failures are not cached), and fails open with redacted
  warnings on decider/malformed-reply errors. This layer currently gates
  `--voice-stream` addressing/intent only — not the main planner;
  `risk`/`step_done`/`target` remain available builders.
- **Completion verification** (`openskydive/verify.py`, optional;
  default off): `--verify off|heuristic|local|openai-compatible[:model]`
  (or env `OPENSKYDIVE_VERIFIER`) checks a planner's completion claim
  before accepting it. `heuristic`/`local` are offline event/history
  checks; `openai-compatible` asks a strict JSON verifier with the
  latest screenshot. The session retries rejected claims with verifier
  feedback up to `--max-re-verifications N` (default 2; 0 = one attempt
  total), records `SessionResult.verified` / `verification_reason` /
  `verification`, and emits `verify`, `verify-error`, and `unverified`
  events; exhausting retries stops with `stopped_by=unverified`.
  Stop/steer take precedence (including during verification), dry-run
  previews are never completion evidence, and verifier errors are
  redacted. A screenshot is sent only when an OpenAI-compatible verifier
  is configured.
- **Optional local speech-to-text** ([`docs/LOCAL-STT.md`](docs/LOCAL-STT.md)):
  when `OPENSKYDIVE_STT_CMD` is unset and a recorder is available, CLI/
  overlay voice input auto-selects the external **Hex** CLI's Parakeet
  Unified English model; GUI listening uses
  `OPENSKYDIVE_GUI_STT=hex|whisper|auto` (default `auto`: Hex when
  available, falling back to in-process faster-whisper). Temp WAVs are deleted on completion,
  failure, or timeout, structured `busy` errors use bounded retries, and
  models are external downloads — never bundled.
- **Secret redaction** (`openskydive/redact.py`): provider error
  messages scrub configured API keys/tokens, `Authorization` headers,
  URL credentials, and token-shaped strings before display or logging,
  so raw keys do not leak in errors.

The shared binary analysis of Freefall's Linux client is in
[`docs/GHIDRA-FREEFALL.md`](docs/GHIDRA-FREEFALL.md) (Ghidra MCP was used
only as an external reverse-engineering tool; OpenSkydive's own MCP
server support is intentionally deferred/ignored). Open-PR triage and
status are tracked in
[`docs/FREEFALL-OPEN-PRS.md`](docs/FREEFALL-OPEN-PRS.md).

Remaining gaps relative to Freefall are tracked honestly in
[`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md): no Background
app-targeted-input mode, no native line-streaming planner dispatch,
decider use beyond `--voice-stream` addressing/intent (not the main
planner/safety), no bundled VAD/early-transcription/model-judged intent
or pinned model catalog (local STT itself is optional and external),
and no routines/tasks store yet. MCP server support is intentionally
deferred.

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

# Planned hybrid: LLM plans the task once, Dexter grounds pointer steps live
# (needs the upstream Dexter server — see docs/DEXTER.md):
python3 -m openskydive --backend planned --instruction "click the center of the screen"

# d1-Omni pilot server (local quantized model — see docs/D1-OMNI.md):
OPENSKYDIVE_D1_URL=http://127.0.0.1:8000/v1/systemone \
  python3 -m openskydive --backend d1-omni --instruction "click the center of the screen"

# Interactive REPL (also: /voice /speed 2 /stop /resume /quit; lines typed while running steer the task):
python3 -m openskydive

# GUI control window — web Flight Deck by default (served locally, opened
# in a Chromium/Chrome app window; needs a Chrome/Chromium browser + display):
python3 -m openskydive --gui

# Legacy Tk control panel (instruction entry, Run/Stop, cursor speed; needs tkinter + DISPLAY):
python3 -m openskydive --gui --gui-backend tk

# Control modes: drive (default), dry-run (preview only, no desktop input), guide (annotate/speak only)
python3 -m openskydive --mode dry-run --instruction "scroll down 2"
python3 -m openskydive --backend openai-compatible --mode guide --instruction "explain the screen"

# Instant commands are on by default; disable them to always call the planner:
python3 -m openskydive --no-instant-commands --instruction "scroll down 2"

# Optional fast decider for voice addressing/intent checks (off by default; also OPENSKYDIVE_DECIDER)
# specs: off|local|openai-compatible[:model]|ollaya[:model]
python3 -m openskydive --voice-stream --decider local
python3 -m openskydive --voice-stream --decider openai-compatible
python3 -m openskydive --voice-stream --decider ollaya:laya:multilingual

# Optional completion verification (off by default; also OPENSKYDIVE_VERIFIER)
python3 -m openskydive --verify heuristic --instruction "click at 42,77"
python3 -m openskydive --verify openai-compatible --max-re-verifications 2 --instruction "click Apply"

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
| provider `dexter` | Steelman Labs **Dexter-1 0.8B** (Apache-2.0) VLA manipulator server, spoken via its real binary `vla_protocol` — see [`docs/DEXTER.md`](docs/DEXTER.md); weights (4.4 GB) are never bundled, serve them with the upstream server (`pip install openskydive[dexter]` for the client deps) |
| provider `hybrid` | Dexter-first realtime routing: local VLA gestures execute immediately while semantic steps (typing, opening apps) go to a chat LLM; a failing leg degrades to the other instead of killing the step |
| provider `planned` | The chat LLM plans the complete task **once**; Dexter re-grounds each pointer step on the fresh frame live, type/open/annotate steps pass through as planned — one LLM call per task (live-verified) |
| provider `d1-omni` | LiquidAI **d1-Omni-2B** single-pass decision model (text+image+audio in → typed answers/boxes out) via a local quantized-GGUF server at `OPENSKYDIVE_D1_URL`; the current integration clicks a 3×3 grid — see [`docs/D1-OMNI.md`](docs/D1-OMNI.md) |
| provider `fallback` | Tries configured real backends in order (OpenAI-compatible/Dexter/d1-omni when set), then mock — a failing backend never kills the step |
| provider `realtime-audio` | Experimental realtime-audio adapter (audio chunks → function-call actions; needs `websockets` + API key + `OPENSKYDIVE_REALTIME_URL`, fake-transport proven incl. audio session steps, chunk-source streaming + `--voice-audio-stream` CLI) |

Voice: set `OPENSKYDIVE_STT_CMD` to your own speech-to-text command (always
wins) and use `--voice` or `/voice` (or `--voice-stream` with
`OPENSKYDIVE_STT_STREAM_CMD` for partial transcripts + accumulating early steps).
When `OPENSKYDIVE_STT_CMD` is unset and a recorder (`OPENSKYDIVE_RECORD_CMD`
or `arecord`) is available, CLI/overlay mic input auto-selects the local
external **Hex** CLI's Parakeet Unified English model; GUI listening uses
`OPENSKYDIVE_GUI_STT=hex|whisper|auto` (default `auto`: Hex when available,
falling back to in-process faster-whisper). Hex models are external and not
bundled; temp WAVs are deleted on completion/failure/timeout. Speech output
uses `espeak`/`spd-say`/`flite` when present. Without tools, voice degrades to
text events — it never crashes the session, and audio is never retained by
OpenSkydive. See [`docs/LOCAL-STT.md`](docs/LOCAL-STT.md).

## Speed optimization pass (2026-12-16)

A profiling pass removed avoidable harness overhead around model calls:
tuned executor pacing, early post-action frame wakeups, adaptive
`post_action_settle_s` (default 0.05 s, tunable via `SessionConfig` only —
no CLI flag yet), static-frame dedupe in the model-facing stream, bounded
content-keyed provider image caches, and Dexter connection/session
reuse. These are **low synthetic/mock/fake-transport numbers only**, not
live LLM or OSWorld latency claims: e.g. the local dot-reaction median
went 52.7 ms → 22.5 ms, an open/circle/type mock flow 0.293 s → 0.082 s,
and warm overlapping 8-frame `plan_stream` encoding 257.7 ms → 60.4 ms.
See [`docs/SPEED-OPTIMIZATION.md`](docs/SPEED-OPTIMIZATION.md) for the
full before/after tables, methods, and remaining tradeoffs. Provider
caches store bounded, content-digest-keyed encoded bytes (no `Frame`
object references), are cleared by `clear_caches()`/`close()` and at the
end of each task, and never change the no-retention default.

## Safety & privacy (by design)

- **Stop instantly**: on-screen stop button (Tk overlay), **Esc Esc**,
  or toggling the session.
- **User always wins**: if you grab the mouse, the agent pauses until
  you resume it.
- **Confirmation before irreversible actions** (sending, deleting):
  denied by default; prompt on a TTY; in the web UI an approval card
  asks in the browser (auto-deny on timeout; Stop permanently denies
  pending approvals and rejects late/concurrent confirms — race-tested).
  `--auto-confirm-risky` is an explicit opt-in.
- **Web UI hardening**: the HTTP/SSE server binds loopback only and
  validates `Host`/`Origin`, requires `application/json` on POST, bounds
  bodies (64 KiB) and rejects chunked `Transfer-Encoding`, rejects
  non-finite JSON constants, and strictly validates field types
  (`requestId` string + boolean `approve`, string instructions/steer,
  finite speed in 0.1–10). The approval card is an accessible modal
  (`role="alertdialog"`, focus trap/restore, keyboard/Escape deny,
  countdown announcements).
- **Safety/parser hardening**: shell deny rules cover remote-script
  execution via pipes/separators/substitutions, forced recursive `rm`
  flag spellings, and backslash-newline continuations; instant-parser
  PR fixes add curly-quote/NFC/whitespace/chord/punctuation handling and
  right-modifier aliases without bypassing guard/mode checks.
- **Secret-safe errors**: provider error messages are redacted of
  configured API keys/tokens, URL credentials, and token-shaped strings
  (`openskydive/redact.py`), with credential scrubbing also applied to
  verifier/decider/STT error paths.
- **Replay validation**: `replay.py` reports line-numbered malformed
  JSON/field-type/non-finite-argument errors with path diagnostics and
  structured exit codes in `scripts/replay_events.py`.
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

- **Live video into the model** is partial: the local frame feed is
  continuous, and `plan_stream` sends the recent frame *sequence* with
  timestamps per request, but it is not token-level live video into the
  model while an action executes. Realtime audio-token streaming and
  speculative “starts while you are still talking” behaviour beyond
  verb+object partials are also not implemented (provider-dependent).
- **No ChatGPT-style in-app entry point**: launch is the `openskydive`
  command / `openskydive.desktop` icon, and the global toggle shortcut
  (`--toggle-shortcut`, Ctrl+Shift+O) is X11-only.
- **Dexter-1** needs its separate 4.4 GB weights + upstream server; it
  grounds pointer gestures only (it cannot type or open apps alone —
  hence `planned`/`hybrid`), and closed-loop live runs on static screens
  drift/repeat instead of stopping cleanly.
- **d1-Omni pilot**: GGUF box output is unsupported by the local server,
  so clicks use a 3×3 grid (~⅓-screen precision); a small desktop icon
  was missed by the present-gate in the pilot run.
- **Wayland** is live-verified under headless sway (grim capture + wtype
  typing into foot; tools built from source — `docs/BUILDING-TOOLS.md`,
  gated tests `tests/test_live_wayland.py`). Interactive portal consent
  dialogs remain partial; the `ydotool` path is unproven (`/dev/uinput`
  denied in Termux). X11 is likewise live-verified
  (`tests/test_live_x11.py`).
- **Realtime audio endpoint** is unverified against a real service
  (fake-transport proven); it needs `websockets`, an API key, and
  `OPENSKYDIVE_REALTIME_URL`.
- **No vendor speed/accuracy benchmark claims are made** (OpenAI's 17–26×
  and OSWorld numbers are *their* model's, per `SPEC.md` E6; local
  synthetic/mock speed numbers above are harness-only, not live-model claims).
- **Freefall comparison gaps** (see
  [`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md)): Background
  app-targeted-input mode, native line-by-line streaming planner
  dispatch/StreamGuard, typed decider use beyond the `--voice-stream`
  addressing/intent gate (main planner/safety still don't use it),
  bundled VAD/early-transcription/model-judged intent or a pinned model
  catalog (optional external local STT exists via
  [`docs/LOCAL-STT.md`](docs/LOCAL-STT.md)), routines/tasks/app notes
  stores, and an MCP server (intentionally deferred/ignored).

## Benchmarks

```bash
make benchmark   # local task+latency suite (synthetic/mock + fixture-server HTTP latency; recorded in docs/BENCHMARKS.md)
python3 scripts/benchmark.py --scored       # six OSWorld-style tasks, exact action-sequence criteria (local 6/6)
python3 scripts/benchmark.py --reaction   # dot-reaction harness vs the eval-video 278/178 ms targets (local pipeline only)
python3 scripts/benchmark.py --live   # real X11 desktop tasks (DISPLAY + xdotool/scrot/xterm)
python3 scripts/benchmark.py --live-wayland   # real Wayland tasks (sway + grim/wtype/foot)
python3 scripts/replay_events.py <events.jsonl>   # deterministic replay incl. denied/blocked (+args) comparison (synthetic/mock)
```

Local regression harness only — not an OSWorld/GPT-class claim (see SPEC F14).

## Documentation

- [`SPEC.md`](SPEC.md) — parity matrix (F1–F17) + evidence ledger (E1–E9): what Skydive does, what we do, what is measured vs unknown.
- [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) — every recorded run: latencies, speed/STT summaries, live desktop attempts (including the failures), loop notes.
- [`docs/FREEFALL-ANALYSIS.md`](docs/FREEFALL-ANALYSIS.md) — Freefall reverse-engineering/architecture review and honest feature comparison with OpenSkydive.
- [`docs/FREEFALL-OPEN-PRS.md`](docs/FREEFALL-OPEN-PRS.md) — triage of Freefall's open PRs and what was covered/deferred in OpenSkydive.
- [`docs/GHIDRA-FREEFALL.md`](docs/GHIDRA-FREEFALL.md) — static Ghidra binary analysis of the Freefall v0.2.0 Linux client.
- [`docs/LOCAL-STT.md`](docs/LOCAL-STT.md) — local Hex Parakeet Unified English STT integration, fallback, privacy, and measured timings.
- [`docs/OLLAYA.md`](docs/OLLAYA.md) — typed Ollaya decision backend integration and current live verification status.
- [`docs/SPEED-OPTIMIZATION.md`](docs/SPEED-OPTIMIZATION.md) — 2026-12-16 profiling/speed pass, synthetic measurements, tradeoffs, and remaining plan.
- [`web/README.md`](web/README.md) — web Flight Deck frontend architecture, API/SSE contract, validation, development/build commands, and generated assets.
- [`docs/DEXTER.md`](docs/DEXTER.md) — Dexter-1 server setup, `vla_protocol` flow, measured RTX 3050 results.
- [`docs/D1-OMNI.md`](docs/D1-OMNI.md) — d1-Omni-2B quantized serving guide and pilot measurements.
- [`docs/MODEL-RESEARCH-2026-12-16.md`](docs/MODEL-RESEARCH-2026-12-16.md) — which small open model can rival Skydive at ms latency (evidence for the Dexter/d1-Omni choices).
- [`docs/PARITY-AUDIT-2026-12-16.md`](docs/PARITY-AUDIT-2026-12-16.md) — audit that corrected SPEC overstatements (F1/F5/F10).
- [`docs/ROADMAP.md`](docs/ROADMAP.md) — loop-by-loop progress notes.
- [`docs/TESTING-LINUX-MINT.md`](docs/TESTING-LINUX-MINT.md) — testing plan for a Linux Mint desktop.
- [`docs/UPSTREAM.md`](docs/UPSTREAM.md) — prior-art evaluation (opensky) and adopted patterns.
- [`docs/BUILDING-TOOLS.md`](docs/BUILDING-TOOLS.md) — building the Wayland tools (sway/grim/wtype/foot) from source for live tests.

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
- LiquidAI — [d1-Omni-2B](https://huggingface.co/LiquidAI/d1-Omni-2B)
  (LFM Open v1.0) single-pass decision model; optional pilot backend
  via a local quantized server, no weights included.

## Development

```bash
make test    # python3 -m unittest discover -s tests -v  (headless, stdlib only)
make demo
```

Fresh full headless suite: **793 tests OK (skipped=42)** (2026-12-16,
`env -u DISPLAY -u WAYLAND_DISPLAY .../python -m unittest discover -s tests -q`).

Commits are small and atomic (one concern each) so any change can be
reverted independently with `git revert <sha>`. A ready-to-activate
GitHub Actions workflow is in `docs/ci/tests.yml.example` (the pushing
token lacked the `workflow` scope; move it to
`.github/workflows/tests.yml` once granted).

## License

MIT — see [`LICENSE`](LICENSE).
