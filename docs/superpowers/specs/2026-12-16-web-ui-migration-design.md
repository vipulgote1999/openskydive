# OpenSkydive Web UI Migration — Design

Date: 2026-12-16
Status: Approved by owner (delegated decision; Option 2 — local web UI)

## Why

The Tk control window is a 540×248 utility panel: header, one-line
entry, Run/Stop, speed slider, footer. It cannot present the live
conversation and action timeline that makes an always-on computer-use
agent trustworthy, and its typography/motion ceiling is far below what
users expect from a Skydive-style product. Owner chose to migrate the
primary `--gui` surface to a modern frontend framework if Tk cannot
match modern web UI quality.

## Decision

Build a **React 19 + TypeScript + Vite** frontend (`web/`) served by a
new stdlib-only Python HTTP/SSE server (`openskydive/webui.py`). The
compiled static bundle lives in `openskydive/webui/static/` so the
runtime install stays Python-standard-library-only and no Node/npm is
needed to run OpenSkydive. `--gui` launches the web UI in a dedicated
Chromium/Chrome app window (`--app=`) and blocks until that window
closes; existing `openskydive/gui.py` Tk code remains intact as an
explicit fallback/host-embedding path (`--gui-backend tk`).

Why not Tk-native: Tk cannot match CSS/SVG motion, typographic
control, responsive layout, or rich streaming timeline interactions
without compromising the deadline and the project's maintainability.
Why not Electron/Tauri: both add a Node/Rust + Chromium/runtime
toolchain and large binaries to an otherwise stdlib-only Linux tool;
a local web server + Chrome app mode gives the same chromeless desktop
window with none of that at runtime.

## Live session contract

- `AgentSession` gets an optional `event_listener` hook (exception-safe,
  called from `_event`) so the UI sees events while a run is in flight.
- `WebUiController` owns run submission, live event capture, steering,
  stop, speed, and an in-memory turn log. Each turn stores instruction,
  timestamp, status, events, and result summary.
- HTTP API (127.0.0.1, ephemeral port by default):
  - `GET /` + static bundle, `GET /api/snapshot`
  - `GET /api/events` — SSE stream (`snapshot`, `event`, `turn`,
    `state`, heartbeat comments)
  - `POST /api/run {instruction}`, `POST /api/steer {text}`,
    `POST /api/stop`, `POST /api/speed {value}`, `POST /api/quit`
- SSE reconnect sends a fresh snapshot, so a browser refresh mid-run
  restores the conversation and current state.

## Aesthetic direction: "Nocturne Flight Deck"

A deep-ink observatory instrument, not a generic dark SaaS dashboard.

- **Palette:** ink `#060D14`, panel `#0C1822`, raised `#122431`,
  porcelain text `#F2F7F5`, sea-mist muted `#8BA6AE`, signal mint
  `#7AF5D2`, ember coral `#FF785E`, caution amber `#FFC65C`, voice
  blue `#67B6FF`. Fine cyan hairlines and grain overlay; no purple
  gradient wash.
- **Type:** Bricolage Grotesque (organic grotesk display + brand),
  Manrope (body/UI), IBM Plex Mono (actions, timestamps, code-like
  data). Bundled locally via `@fontsource-variable` to stay offline.
- **Memorable element:** the **Presence Orb** — a generated cutout
  glass-iris bloom suspended inside layered rotating SVG orbits with
  drifting particles and a state-reactive halo. It breathes when idle,
  orbits/pulses amber while planning/acting, ripples with live audio
  while listening, and settles mint on completion.
- **Layout (desktop 1180–1440px):** thin top rail (brand + status pill +
  provider/model chips); below it a two-column stage: left ~340px
  Presence column (orb, state, waveform, live metrics, speed control,
  safety stop note), right flexible **Flight Log** (scrollable
  conversation + action timeline) with a docked glass composer.
  Collapses to one column under 860px, presence shrinks to a compact
  banner; conversation becomes primary.
- **Live conversation design (from research):** user turns in compact
  right-aligned bubbles; agent turns unbubbled with an avatar and
  vertical action rail; action cards show state icons, human labels,
  raw action monospace, risk/duration; active step has shimmer label,
  rolling timer and animated rail; blocked/denied/error states are
  explicit; streaming caret/fade for current content; "Follow live"
  pill when scrolled up; auto-scroll only when near bottom; accessible
  `role="log"` with polite live region (not every token).
- **Motion:** orchestrated load stagger; orb state transitions;
  background aurora drift; action-card rise + check draw; timeline
  rail fill; shimmer on active rows; composer send→stop morph; hover
  lift/press; speed slider tick; all gated by `prefers-reduced-motion`.
- **Generated assets:** imagegen MCP produces a bloom mascot and a
  cursor-spark on flat single-color (`#FF00FF`) backgrounds; a build-time
  Pillow script chroma-keys them to RGBA cutouts committed into the web
  bundle; UI also uses custom inline SVG icons for crisp action glyphs.

## States to design and verify

Idle/empty (with starter prompts), running/thinking, running/acting,
listening (level + persistent), paused/user takeover if reported,
completed, stopped, blocked/denied/error, disconnected SSE, model
status loaded/loading/unloaded/low-memory, narrow viewport, reduced
motion, keyboard focus.

## Non-goals / limits

- No cloud calls, no external font/CDN requests at runtime.
- No change to agent loop semantics, safety guard, overlay or input
  backends.
- Tk GUI remains available (`--gui-backend tk`) for embedding/compat.
- No full voice capture UI in this pass; listening indicator reflects
  session state and Ctrl+Space still controls it.

## Verification

- Python unit tests for event hook + web controller + HTTP/SSE API +
  built-asset serving; full existing suite must stay green.
- Live browser check under Xvfb/Chrome: screenshots of idle, running
  mock task with live actions, listening state, completed/error states,
  narrow layout; interaction test via CDP for submit/steer/stop/speed;
  reduced-motion pass; updated `assets/screenshot-gui.png` and README.
