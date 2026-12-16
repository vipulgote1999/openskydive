# OpenSkydive Web UI — Nocturne Flight Deck

The React 19 + TypeScript + Vite frontend for OpenSkydive's `--gui` control
surface. It replaces the legacy Tk panel as the default GUI; the Tk panel
remains available with `--gui-backend tk`.

## Runtime model

- `python -m openskydive --gui` starts a **Python stdlib-only HTTP + SSE
  server** (`openskydive/webui.py`, bound to `127.0.0.1` on an ephemeral port
  by default) serving the prebuilt bundle from `openskydive/webui/static/`.
- The server opens the URL in Chrome/Chromium app mode (`--app=`, 1280×880,
  chromeless window) with a temporary `--user-data-dir` profile.
- Closing the browser window exits the GUI and cleans up the server/profile.
  `POST /api/quit` triggers the same shutdown.
- No Node, npm, or third-party Python packages are needed at runtime. The
  committed static bundle is what Python serves.
- Browser discovery checks `google-chrome`, `chromium`, `chromium-browser`,
  `brave-browser`, and `microsoft-edge`. A `DISPLAY`/`WAYLAND_DISPLAY` is
  required. Missing assets or browser produce a `BackendUnavailable` error.

## Local development

```bash
cd web
npm install          # or: npm ci
npm run dev          # Vite dev server on http://localhost:5173
```

`vite.config.ts` proxies `/api` to `http://127.0.0.1:8765` during development,
so run the Python side with a fixed port matching that proxy if you need live
API calls. `npm run dev` alone is enough to iterate on layout/components with
an unconnected state.

```bash
npm run build        # tsc --noEmit && vite build
```

`npm run build` writes the production bundle to
`openskydive/webui/static/` (emptying the directory first). **Rebuild whenever
anything under `web/src` changes** — the committed static bundle is what the
Python server actually serves. `npm run preview` serves a local build for
checking.

## Architecture & data flow

### Backend endpoints (`openskydive/webui.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/snapshot` | Current `{ turns, state, now, pendingConfirm }` snapshot |
| GET | `/api/events` | SSE stream with 8 event types: `snapshot`, `event`, `turn_started`, `turn_finished`, `state`, `confirm_request`, `confirm_resolved`, `shutdown` (plus keep-alive comments) |
| POST | `/api/run` | `{ instruction }` start a new turn |
| POST | `/api/steer` | `{ text }` queue a mid-task steer while running |
| POST | `/api/stop` | Stop the active instruction (also permanently denies pending approvals) |
| POST | `/api/speed` | `{ value }` cursor speed (0.1–10 finite) |
| POST | `/api/mode` | `{ mode }` switch `drive` / `dry-run` / `guide` while idle |
| POST | `/api/confirm` | `{ requestId, approve }` resolve a pending approval card (strict non-empty string id + boolean `approve`; 409 if none/mismatch) |
| POST | `/api/quit` | Close the server and browser window |

`WebUiController` mirrors `GuiController` submit/stop/speed semantics plus an
in-memory turn log and SSE fan-out. It hooks `AgentSession.event_listener`
(exception-safe, chains any previous listener) so live events are captured
while a run is in flight, and polls session state (running, paused-by-user,
listening level, model/provider/backend status, usage) every 200ms, emitting
`state` only when the signature changes. Event timestamps are normalized to
wall-clock seconds for the browser. New SSE connections receive a fresh
`snapshot` first, so a page refresh mid-run restores the conversation and any
`pendingConfirm` card.

`stop()` is race-safe with approvals: under the confirm lock it permanently
denies any pending request and rejects late/concurrent `confirm()` calls, then
stops the session/turn; snapshot/confirm lock ordering avoids deadlocks, mode
changes are atomic with `submit`, and close joins the run worker. HTTP POST
handlers validate loopback `Host` and same-origin `Origin`, require
`Content-Type: application/json`, reject chunked `Transfer-Encoding` (closing
the connection), cap bodies at 64 KiB, reject non-finite JSON constants and
strictly type fields (strings, boolean `approve`, finite speed); errors are
closed so unread bytes cannot desync keep-alive. The server is bound to
`127.0.0.1` (or another loopback host) only.

### Frontend state (`web/src/`)

- `api.ts` — typed `fetch` wrappers for the endpoints above.
- `hooks/useSkydive.ts` — owns `turns`, `state`, `pendingConfirm`,
  `connected`, `loaded`, `error`; fetches the initial snapshot, opens an
  `EventSource("/api/events")` and subscribes to all eight event types.
  Handles `event` by de-duplicating and appending to the matching turn;
  `turn_started`/`turn_finished` replace from their embedded snapshots;
  `state` updates live session state; `confirm_request` shows the approval
  card, `confirm_resolved` clears it; `shutdown` marks disconnected. Actions
  (`run`, `steer`, `stop`, `setMode`, `quit`, `confirm`) surface API errors
  into `error` (benign confirm-race 409 is ignored when SSE resolves it);
  `setSpeed` optimistically updates and debounces `POST /api/speed` by 120ms.
- `types.ts` — `Turn` (`status`: running/done/stopped/error, `events`,
  `summary`, `executed`, `wouldExecute`, `blocked`, `denied`, `stoppedBy`),
  `SessionEvent`, `SessionState`, `Snapshot` (incl. `pendingConfirm`),
  `ConfirmRequest`, and the `StreamEvent` union.
- `format.ts` — event → label/detail/tone/glyph presentation (`presentEvent`),
  including `verify`/`verification` ("Task verified" / "Not verified" /
  "Verification update"), `verify-error` ("Verifier error"), `unverified`
  ("Not verified"), and `denied-risky` approval states ("Approval timed out" /
  "Needs approval" / "Action denied"); orb mode copy (`orbMode`), mode
  metadata (`CONTROL_MODES`), provider/backend labels, turn status labels,
  and time/elapsed formatters.
- `hooks/useNow.ts` — interval ticker used by live timers and orb phases
  while a turn or listening state is active.
- `icons.tsx` — inline SVG icon set and `ActionGlyph` mapping.
- Modes: **drive** (real input), **dry-run** (previews only; results land in
  `wouldExecute`), **guide** (points/annotates/speaks only). The mode switch
  is disabled for non-active modes while `state.running`; the backend rejects
  mode changes during a run with HTTP 409. Instant commands appear as
  `instant` events ("Matched locally — no model call."). Dry-run previews are
  presented from `dry-run` events / `wouldExecute`.

## Component map (`web/src/components/`)

- **TopBar** — brand mark, state status pill (`Standing by` / `In flight` /
  `Listening` / `Paused for you`, `role="status"`), provider/surface chips, and
  a Live/Reconnecting connection indicator.
- **PresencePanel** — eyebrow + mode switch (Drive / Dry-run / Guide),
  **Presence Orb** (generated bloom inside layered SVG rings, satellites and
  halo; state palettes animate idle/running/listening/paused), state title and
  subtitle from `orbMode`, **voice strip** (waveform bars, listening state,
  Ctrl+Space hint), **metrics** (Model, Actions, Elapsed), **speed slider**
  (0.1×–10×, Deliberate→Instant, draft-while-dragging), safety note with
  Esc-Esc reminder and a "Stop now" button while running, privacy caption.
- **FlightLog** — header with turn count and Live ready/Streaming badge;
  scroll container with `role="log"`, `aria-live="polite"`,
  `aria-relevant="additions"`, `aria-busy` while running, tabbable. Auto-scroll
  only when near the bottom; otherwise shows a follow-live **"Jump to live"**
  pill with unread count.
  - `EmptyState` — cursor-spark artwork, headline, and four starter prompt
    buttons that fill and focus the composer.
  - `TurnBlock` — right-aligned prompt bubble (voice marker), agent byline
    with bloom avatar and status badge, elapsed timer, timeline, thinking row,
    and `TurnReceipt`.
  - `TimelineItem` — vertical action rail with tone-tinted glyph markers,
    labels, detail code, optional risk `ML` meta, timestamps; `steer` events
    render as a distinct "You steered" row.
  - `ThinkingLabel` — shimmering rotating phrases ("Reading the screen", …),
    animated dots, elapsed time.
  - `TurnReceipt` — completed/stopped/error summary with action or dry-run
    preview count and duration.
- **Composer** — auto-resizing textarea (Enter runs/steers, Shift+Enter
  newline), send button while idle, Steer + Stop buttons while running,
  listening badge, dismissible `role="alert"` error banner, keyboard hints,
  and connection status footer.
- **ApprovalCard** — modal risky-action approval card (`role="alertdialog"`,
  `aria-modal="true"`, labelled/described, focus trap + focus restore,
  Escape/Deny, Allow once, 100ms countdown bar/timer, coarse screen-reader
  countdown announcements, auto-deny at zero, duplicate-submit guard,
  per-request state reset). Rendered above the app when
  `snapshot.pendingConfirm` / `confirm_request` is present; decisions POST
  `/api/confirm`.

## Design system

`web/src/styles.css` defines the **Nocturne Flight Deck**: a deep-ink
observatory instrument with glass panels, fine cyan hairlines, grain overlay,
and ambient aurora/grid layers (spotlight follows the pointer unless reduced
motion is requested).

- **Palette tokens (CSS variables):** `--ink #060d14`, `--ink-deep #04090f`,
  `--panel #0b1721`, `--panel-2 #0f1f2b`, `--raised #132a38`,
  `--text #eff7f4`, `--muted #8fa9b2`, `--dim #5e7680`, `--mint #79f2d2`,
  `--mint-strong #a9ffe9`, `--coral #ff7a5c`, `--coral-strong #ffa18c`,
  `--amber #ffc65c`, `--amber-strong #ffe1a3`, `--blue #6cb8ff`,
  `--violet #c9a8ff`, plus `rgba` soft/line variants (`--line`,
  `--line-strong`, `--mint-soft`, etc.). Radii `--radius-xl 28px` through
  `--radius-sm 12px`; easings `--ease-out`, `--ease-spring`.
- **Fonts (bundled locally via `@fontsource` in `main.tsx`):** Bricolage
  Grotesque Variable (display/brand), Manrope Variable (body/UI), IBM Plex
  Mono (actions, timestamps, code data). No CDN or network requests.
- **Motion:** keyframes for `dropIn`, `panelIn`, `riseIn`, `bubbleIn`,
  `stepIn`, `turnIn`, `spin`, `orbitTilt`, `ambientDrift`, `grainShift`,
  `pulseRing`, `pulseDot`, `orbBreathe`, `coreBreathe`, `bloomFloat`,
  `satelliteDrift`, `cursorFloat`, `floatDot`, `waveBar`, `typingDot`,
  `shimmerMove`, `stopPulse`, `composerGlow`, with staggered reveal delays.
  `@media (prefers-reduced-motion: reduce)` collapses all animation/transition
  durations, disables decorative animations, and swaps the shimmer to solid
  color; JS scroll/pointer effects also check the media query.
- **Responsive:** `@media (max-width: 920px)` collapses to one column with a
  compact two-column presence banner and hidden status pill; `@media
  (max-width: 640px)` shrinks the orb/waveform, stacks starter cards, hides
  chips, and tightens spacing. A short-height rule (`max-height: 760px`)
  compacts the desktop layout; under 1120px the second chip is hidden.
- **Accessibility:** log has `role="log"` with polite live region and
  `aria-busy`; status pill `role="status"`; errors `role="alert"`; the
  approval card is an accessible `role="alertdialog"` with focus trap/restore,
  Escape deny, keyboard reachable Deny/Allow buttons, and countdown
  announcements; controls and groups have labels (`aria-label`,
  `aria-pressed`, visually hidden label for the prompt); focus-visible
  outline on all interactive elements; keyboard Enter/Shift+Enter submit,
  range slider keyboard support, starter buttons and dismiss/stop controls
  are native buttons; decorative orbs, ambient layers, and glyphs are
  `aria-hidden`.

## Generated assets

`web/src/assets/bloom.png` (Presence Orb / avatar bloom) and
`web/src/assets/cursor.png` (empty-state cursor-spark) were generated with the
image-generation tooling on a flat solid magenta `#FF00FF` background; the source
JPGs were deleted after conversion. They were converted to RGBA cutouts with:

```bash
python web/scripts/chroma_key.py SRC DST [--preview OUT]
```

The script requires Pillow and is **build-time only**; the shipped bundle contains
only the RGBA PNGs, so runtime has no Node or extra Python dependencies.
Provenance: these two PNG assets are AI-generated for this project. All other
glyphs are hand-authored inline SVG in `icons.tsx`.

## Testing & QA

- Python tests: `python -m unittest tests/test_webui.py` (event hook, web
  controller, confirmation/Stop races and snapshot/confirm concurrency,
  HTTP/SSE API validation including Host/Origin/Content-Type/body cap/chunked
  rejection/strict confirm fields, verification turn streaming, built-asset
  serving). Related suites: `tests/test_gui_voice.py` (Hex/whisper fallback
  and `GuiVoiceListener`), `tests/test_cli.py` (listen-watcher start/stop
  lifecycle), `tests/test_verify_session.py`, `tests/test_verify.py`, and
  `tests/test_gui_summary.py` for verifier integration/summary formatting.
  Keep the full suite green.
- Fresh full headless suite: **793 tests OK (skipped=42)** (2026-12-16,
  `env -u DISPLAY -u WAYLAND_DISPLAY .../python -m unittest discover -s tests -q`).
- Manual visual check: run the UI under Xvfb with a Chrome window using
  `--app=http://127.0.0.1:<port>` (or launch `run_web_gui` with a synthetic
  session) and inspect idle, running, listening, paused, stopped/error,
  approval card, verifier events, narrow-viewport, keyboard-focus, and
  reduced-motion states.
- Note: dimming seen in older Tk-overlay screenshots was caused by the
  environment's metacity compositor, not the web UI.
- A quick sanity check of dev output is `cd web && npm run build` to confirm
  TypeScript compiles and the bundle lands in `openskydive/webui/static/`.
  The current built bundle referenced by `static/index.html` is
  `assets/index-DpIZiYvv.js` (`assets/index-BdgjV6pQ.css`).

## Known limits

- No Background mode.
- Voice capture is wired as a background listener, not a push-to-toggle button
  inside the page: `run_web_gui(..., listen_mode=...)` starts the shared
  global Ctrl+Space listener (`start_listen_watcher`) plus the background
  `GuiVoiceListener`; while `session.listening_active` is true it records
  segments, transcribes locally via `VoiceTranscriber` (Hex CLI
  Parakeet Unified English when available, faster-whisper fallback), and
  submits non-empty transcripts as voice turns. The voice strip is a live
  listening/level indicator driven by session state; Ctrl+Space/configured
  shortcuts toggle capture, and no microphone UI/device picker is exposed in
  the browser.
- The web UI requires built static assets and a Chrome/Chromium-family browser
  (plus `DISPLAY`/`WAYLAND_DISPLAY`). Use `--gui-backend tk` where unavailable.
