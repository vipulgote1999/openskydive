# Changelog

All notable changes to OpenSkydive are documented here.
This project follows a continuous-improvement loop; see
`docs/ROADMAP.md` for per-loop records and `docs/BENCHMARKS.md`
for measured results with live outputs.

## [Unreleased]

### Web UI
- Migrated the default `--gui` control surface to the **web Flight Deck**:
  a React 19 + TypeScript + Vite frontend (`web/`) served by a stdlib-only
  HTTP/SSE server (`openskydive/webui.py`) on `127.0.0.1` and opened in a
  Chromium/Chrome app window. The legacy Tk panel remains available with
  `--gui-backend tk`.
- Live conversation/action timeline with turn receipts and dry-run
  previews, state-reactive Presence Orb, Drive/Dry-run/Guide mode switch,
  cursor speed control, voice/listening strip, reconnect snapshot +
  SSE fan-out, generated bloom/cursor cutout assets, reduced-motion and
  narrow-layout support.
- Risky-action approval card in the browser (`confirm_via_ui` default
  for the web GUI, `/api/confirm`, SSE `confirm_request`/`confirm_resolved`,
  30 s auto-deny timeout; Stop denies pending approvals). CLI/Tk
  confirmation behavior is unchanged.

### Control modes and instant commands
- `--mode drive|dry-run|guide` plus web UI mode switching: Drive uses
  real input; Dry-run records `would_execute` previews and emits
  `dry-run` events without sending desktop input; Guide annotates/speaks
  only and refuses acting commands with `guide-refused`. Prompt-based
  providers receive per-mode hints.
- Instant local command matching (`openskydive/instant.py`): scroll/pages,
  click/double/right-click, quoted/guarded `type`, `press` chords,
  safe `open`, and 15 s `again`/`a little more`, executed through the same
  safety guard, mode handling and input executor; `--no-instant-commands`
  disables it.

### Decision layer and safety
- Optional fast decider layer (`openskydive/decide.py`):
  `--decider off|local|openai-compatible` (or `OPENSKYDIVE_DECIDER`) with
  typed `addressed_to_agent`/`target`/`step_done`/`risk`/`needs_replan`
  questions, offline local heuristics, and structured OpenAI-compatible
  JSON responses. Wired into `--voice-stream` voice-addressing checks
  and fails open on decider errors.
- Provider error secret redaction (`openskydive/redact.py`): configured
  API keys/tokens, `Authorization` headers, URL credentials, query
  tokens, and token-shaped strings are scrubbed from error messages.

### Docs and tests
- Added `docs/FREEFALL-ANALYSIS.md` (Freefall architecture review and
  OpenSkydive comparison) and `web/README.md` (web UI dev/build docs).
- Added tests for instant commands, control modes, web UI approvals/API,
  decision layer, voice decider wiring, CLI controls, and redaction.

### Providers
- Dexter-1 0.8B backend now speaks the real upstream binary
  `vla_protocol` (v106): startup probe is a config handshake that
  verifies the server and reports `model=dexter-1-0.8b`; each plan step
  runs view/warmup/session/instruction/obs and maps ActionsMessage rows
  to Actions. Live-verified 2026-12-16 on RTX 3050 (model loaded on
  `cuda:0`, ~300 ms/model call). Client deps moved to the
  `openskydive[dexter]` extra. See `docs/DEXTER.md`.

## [0.2.0]

### Capture
- Continuous latest-frame streaming closed loop (producer thread,
  strictly advancing frame sequence numbers).
- X11 in-process capture via libX11 (`XGetImage`, depth 24/32,
  multi-screen via `OPENSKYDIVE_X11_SCREEN`) with scrot/maim/import
  fallbacks.
- Wayland portal ScreenCast frames through the direct
  xdg-desktop-portal-wlr implementation + PipeWire/GStreamer
  (persistent streaming pipeline, named output selection), with
  grim/screencopy fallback in auto mode.

### Input
- X11 xdotool input including streamed drag; Wayland ydotool/wtype
  plus pure-Python `zwp_virtual_keyboard_v1` typing and
  `zwlr_virtual_pointer_v1` click/scroll with multi-output extent
  selection; sway-IPC drag fallback when virtual-pointer grabs do
  not engage.
- Global unfocused Esc-Esc stop on X11 via root-window `XGrabKey`
  grab + keyboard replay; focused-TTY key watcher as fallback.

### Providers and voice
- Providers: deterministic mock, OpenAI-compatible (history-aware:
  last 10 executed actions as prior assistant turns over real HTTP),
  Dexter-1 (fail-fast WS probe, gesture→action mapping with
  move-before-click coalescing, stdin/stdout bridge preset),
  experimental realtime-audio adapter (text + audio-session steps,
  streaming chunk source, `--voice-audio-stream` CLI), and a
  fallback chain (primary → ... → mock).
- Voice: external STT (one-shot mic with transient WAV deletion),
  streaming partial transcripts with accumulating verb+object
  lookahead, spoken action announcements, `speak` / annotate /
  overlay-style actions.

### Safety and privacy
- Rule-based guard (destructive patterns blocked, risky actions
  confirmed), 0–100 risk scoring, and a seed-trained naive-Bayes
  `ml_risk` signal (word/bigram/char 3–7-gram features, 40 seed
  phrases per class) recorded on type/key events.
- Per-plan and per-instruction timeouts; frames and audio are
  transient by default (never retained unless explicitly opted in);
  opt-in text/args-only events JSONL with a strict replay tool
  (executed/overlay and denied/blocked structured-args comparison).

### Overlay
- X11 Tk overlay (owner-thread pumped, restylable via commands),
  Wayland layer-shell overlay, and a notification-daemon fallback.

### Benchmarks and live proof
- Local benchmark suite with recorded medians (frame grab, fixture
  HTTP, Dexter bridge) and live modes: X11 typing and sessions
  (mock + HTTP), Wayland typing, portal sessions (mock + HTTP),
  Dexter and realtime session benchmarks.
- Gated live tests under Xvfb/headless sway covering capture,
  typing, pointer focus transfer, drag, portal frames,
  voice-stream early action, and the full provider×desktop matrix.

### Packaging
- sdist/wheel verified from a clean clone; shipped scripts:
  benchmark, Dexter bridge preset, mock OpenAI fixture server,
  portal probe, events replay.

## [0.1.1]
- Auditor-approved re-release: streaming closed loop, wired global
  Esc-Esc paths, mic capture path, real-HTTP provider test, Tk
  overlay thread fix, gated live X11 tests.

## [0.1.0]
- Initial public release: synthetic/X11/Wayland capture and input
  backends, mock/OpenAI-compatible/Dexter providers, safety guard,
  Tk overlay, voice pluggables, demo CLI.
