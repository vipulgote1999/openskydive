# Changelog

## [0.3.4]

### Performance and correctness
- X11 window enumeration now uses one `wmctrl -l` call (~3 ms vs ~63 ms via
  xdotool per-window lookup) with xdotool fallback; launch/dialog readiness
  polling runs every 100 ms without shortening timeout budgets.
- Shortened deterministic fast paths with short post-launch settles and
  bounded Save / Open Document / Excalidraw window-title + file-exists
  conditions. Live action-path improvements: Writer 6.83→2.99 s,
  Impress 6.17→3.50 s, xed 8.19→2.90 s, Nemo 5.92→2.90 s,
  Evince 4.38→1.89 s, cold Calc 4.95→1.62 s, Calculator 3.06→1.29 s,
  Excalidraw 13.73→8.65 s. End-to-end verified Writer/Calc CLI runs: 7 s
  each, verified attempt 1.
- Fixed app-window reuse matching: WM_CLASS now requires a whole component
  match, preventing LibreOffice Calc from focusing GNOME Calculator via the
  `calc` substring; title fallback uses word boundaries.
- Full headless suite: **1533 tests OK (skipped=43)**.

## [0.3.3]

### Performance and responsiveness
- Adaptive verification frame settle: poll in 40ms chunks and return after a
  changed frame plus short quiescence instead of always sleeping the 3.5s
  navigation settle; unchanged fallback and stop/steer behavior preserved.
- Condition-based wait actions: declarative validated window/file readiness
  conditions (until_window_title/gone, until_file_exists/gone,
  until_file_min_bytes) with `seconds` as max cap; Impress/Writer/xed/Evince/
  Nemo fast paths use them and planner prompts discourage unnecessary waits.
  Live direct path: Impress 6.53s, Writer 6.76s, Nemo 5.90s, Evince 4.34s;
  Writer end-to-end CLI 10s (was 25s; -60%).
- Cursor flight clamp reduced 0.55–1.20s → 0.06–0.22s; X11 drag settle sleeps
  reduced while preserving WM motion steps and release safety. Full 45-action
  Excalidraw fast path 13.73s.
- Voice gate fail-closed for clearly incomplete trailing speech when decider
  errors/malformed (actionable commands still fail open).
- GUI poller caches slow status/settings and discovery/status/speech/netpolicy
  logs deduplicated by state, removing ~20 events/sec idle log churn.
- Full headless suite: **1527 tests OK (skipped=43)**.

## [0.3.2]

### Instruction understanding
- Planner prompts (`_SYSTEM`, `_PLAN_SYSTEM`), verifier prompt, Ollaya
  vision completion question, and voice decider prompt now interpret noisy
  speech-to-text/typing by intent: repair obvious target identifier errors
  (spoken emails like `name at gmail dot com`, noisy joined prefixes such as
  `rategmail.com` in Gmail context), preserve requested literal wording, and
  avoid literalizing filler noise into nonsense recipients/domains.
- Form/email planning and verification now fill/require only fields actually
  requested by the user (do not invent a Subject requirement when only a
  recipient/message was requested), and planners are instructed to inspect
  the next screenshot after typing and correct empty/misplaced fields.
- Form/email planning prompt now prefers filling an existing compose window
  and verifying recipient chips/field contents instead of blind repeated clicks.
- Added regression tests for noisy-instruction guidance in planner, verifier,
  Ollaya question and decider prompts. Full headless suite: **1490 tests OK
  (skipped=43)**.

## [0.3.1]

### Performance
- Completion verification: strict positional/literal/placeholder instructions
  skip the redundant local Ollaya call and go straight to the required LLM
  verifier; non-strict primary runs on a daemon worker with hedged fallback
  (`OPENSKYDIVE_VERIFY_HEDGE_S`, default 1.0 s), per-instance timeout/error
  circuit breaker, and Ollaya default timeout reduced 20 s → 8 s (env
  `OPENSKYDIVE_OLLAYA_VERIFIER_TIMEOUT` / `OPENSKYDIVE_OLLAYA_TIMEOUT`).
- Session verification retry fail-fast: one feedback-driven planner retry is
  still allowed, but a repeated no-action plan with no executed action and an
  unchanged screen stops fail-closed as `unverified` without another verifier
  call.
- Tightened deterministic fast-path waits after backend readiness/focus fixes:
  Impress 23.5s→6.75s, Writer 16.5s→7.85s, Calc 10s→4.1s, Nemo 9.6s→6.5s,
  Evince 8s→4.2s, Calculator 4s→2.1s, xed 16s→8.2s.
- Live validated gains: Writer save 25s→14s (-44%), DuckDuckGo strict search
  10s→7s (-30%), Calculator `17.5*4=70` 5s, no-progress task 114.8s→18s (-84%),
  Impress save 31s→24s (action phase 9.5s).
- Full headless suite: **1486 tests OK (skipped=43)**; local benchmark harness
  ALL PASS (open-and-type 67 ms, click-coords 42 ms, circle-and-type 41 ms,
  risky-denied 21 ms) and scored 6/6.

All notable changes to OpenSkydive are documented here.
This project follows a continuous-improvement loop; see
`docs/ROADMAP.md` for per-loop records and `docs/BENCHMARKS.md`
for measured results with live outputs.

## [0.3.0]

### Speed optimizations
- Reduced executor pacing delays (preserving cursor-speed scaling; `wait`
  is 0-delay), added early frame-producer wakeups and adaptive
  `post_action_settle_s` (0.05 s default, `SessionConfig`-only) for
  desktop actions, and deduped consecutive identical static frames in the
  model-facing stream. See `docs/SPEED-OPTIMIZATION.md` (local synthetic/
  mock/fake-transport numbers only).
- `OpenAICompatibleProvider` uses a bounded (16-entry) content-digest-keyed,
  locked PNG/base64 cache; `DexterProvider` reuses a leased persistent
  websocket/config/view/warmup across sequential grounding calls and a
  content-keyed JPEG cache, reconnecting on resolution changes/stale
  sockets. Every provider/wrapper exposes `clear_caches()` and `close()`;
  caches store no `Frame` references and are cleared at task end.

### Local Hex STT integration
- Added stdlib `openskydive/hex_stt.py` and `scripts/hex_stt.py` wrapper
  around the local external **Hex** CLI (`hex transcribe --json`,
  Parakeet Unified English). CLI/overlay `resolve_speech_input()` selects
  Hex automatically when `OPENSKYDIVE_STT_CMD` is unset and a recorder is
  available; GUI `VoiceTranscriber` uses
  `OPENSKYDIVE_GUI_STT=hex|whisper|auto` (default `auto`: Hex then
  faster-whisper fallback).
- Temp WAVs are deleted on completion/failure/timeout, structured `busy`
  replies retry bounded (2 retries/3 attempts), errors are redacted/
  bounded, and models remain external (not bundled). See `docs/LOCAL-STT.md`.

### Completion verification
- Added optional `openskydive/verify.py` (`HeuristicVerifier` and strict
  screenshot `OpenAICompatibleVerifier`) with CLI `--verify
  off|heuristic|local|openai-compatible[:model]` (env
  `OPENSKYDIVE_VERIFIER`, default off) and `--max-re-verifications N`
  (default 2; 0 = one attempt). The session verifies completion claims
  before accepting them, retries rejected claims with verifier feedback,
  records `SessionResult.verified`/`verification_reason`/`verification`,
  emits `verify`/`verify-error`/`unverified` events, and stops with
  `stopped_by=unverified` when exhausted.
- Added the local Ollaya vision verifier (`--verify ollaya[:model]`,
  default `d1:3b-vision`) with a completed-state probability floor and
  `EscalatingVerifier` fallback to the configured LLM verifier on
  rejection/error. Strict rechecks fail closed for explicit cell/row/
  column/sheet/field positions, quoted literals, named placeholders and
  title/text boxes; save/export verification accepts visible edited
  content with the saved filename/path in the app title bar unless a
  file-manager listing was requested. Completion verification also waits
  for browser navigation settle after URL/search `Return`.
- Stop/steer precedence is preserved (including during verification),
  dry-run previews are never completion evidence, verifier errors are
  redacted, and a screenshot is sent only when a screenshot verifier is
  configured.

### Decision layer
- Optional fast decider (`openskydive/decide.py`, `--decider
  off|local|openai-compatible[:model]|ollaya[:model]`, env
  `OPENSKYDIVE_DECIDER`) adds typed
  `addressed_to_agent`/`intent_complete`/`target`/`step_done`/`risk`/
  `needs_replan` builders. Hardened local risk heuristics with 7 more
  languages, format-character stripping, mark/accent handling, and
  underscore/hyphen-joined words (Freefall PRs #981/#629/#695).
  `MalformedDecisionError` distinguishes malformed replies from transport
  failures, and OpenAI-compatible Claude/Anthropic models omit rejected
  `temperature` (#1062/#872).
- Voice checking now asks `addressed_to_agent` + `intent_complete` in one
  call, requires both valid probabilities >= 0.5, caches successful
  verdicts per stream (failures never cached), and fails open with
  redacted warnings (#1181). Added `OllayaDecider` (`openskydive/ollaya.py`)
  for the local typed Ollaya HTTP daemon. Currently gates `--voice-stream`
  addressing/intent, not the main planner. `docs/OLLAYA.md` records live
  status honestly: daemon 0.12.0 active, but `laya:multilingual` is not
  installed and model download is blocked by network failure — live
  `POST /api/decide` remains unverified (unit/fake-transport only).

### Safety, security, and robustness
- Web UI HTTP/SSE hardening: loopback-only binding, `Host`/`Origin`
  validation, required JSON `Content-Type`, 64 KiB body cap, chunked
  `Transfer-Encoding` rejection with connection close, non-finite JSON
  constant rejection, strict field types, and finite speed validation.
- Race-safe approval handling: Stop permanently denies pending approvals
  and rejects late/concurrent confirms; approval card is an accessible
  `alertdialog` with focus trap/restore, Escape deny, and countdown
  announcements; snapshot lock ordering prevents snapshot/confirm
  deadlocks. Controller mode changes are atomic with submit; close joins
  workers; stop joins hung plans.
- Instant/safety PR hardening: curly-quote/NFC/whitespace/chord parsing
  and right-modifier/punctuation aliases (#1101/#719/#1170/#1161/#642/
  #280); shell deny rules for remote scripts via separators/substitution,
  forced recursive `rm` variants, and backslash-newline continuations
  (#1040/#430/#417/#1041).
- Provider-leased connections/caches, `clear_caches()`/`close()` privacy
  cleanup, interrupted-write refusal after close, and secret redaction
  for errors across provider/decider/verifier/STT paths.
- Replay validation (#218/#493/#764): line-numbered malformed JSON/field/
  non-finite `action_args` diagnostics, missing/inaccessible path errors,
  preserved truncated-tail behavior, structured script exit codes, and
  instant-command replay coverage.

### Web UI
- Migrated the default `--gui` control surface to the **web Flight Deck**:
  a React 19 + TypeScript + Vite frontend (`web/`) served by a stdlib-only
  HTTP/SSE server (`openskydive/webui.py`) on `127.0.0.1` and opened in a
  Chromium/Chrome app window. The duplicate legacy Tk panel and xed side
  panel were removed; the web Flight Deck is the sole control UI, with
  Settings including the Ollaya verifier model field and responsive
  desktop/narrow-layout polish.
- Live conversation/action timeline with turn receipts and dry-run
  previews, state-reactive Presence Orb, Drive/Dry-run/Guide mode switch,
  cursor speed control, voice/listening strip, reconnect snapshot +
  SSE fan-out, generated bloom/cursor cutout assets, reduced-motion and
  narrow-layout support.
- Risky-action approval card in the browser (`confirm_via_ui` default
  for the web GUI, `POST /api/confirm`, SSE `confirm_request`/
  `confirm_resolved`, `pendingConfirm` snapshot field, 30 s auto-deny
  timeout; Stop permanently denies pending approvals and rejects late
  confirms). CLI/Tk confirmation behavior is unchanged.
- Accessibility/state fixes (approval card focus/keyboard/Escape
  semantics, live/unverified state handling, format labels for
  `verify`/`verify-error`/`unverified` and approval states) and rebuilt
  static bundle `index-DpIZiYvv.js` (`index-BdgjV6pQ.css`).

### Providers
- Dexter-1 0.8B backend now speaks the real upstream binary
  `vla_protocol` (v106): startup probe is a config handshake that
  verifies the server and reports `model=dexter-1-0.8b`; each plan step
  runs view/warmup/session/instruction/obs and maps ActionsMessage rows
  to Actions. Live-verified 2026-12-16 on RTX 3050 (model loaded on
  `cuda:0`, ~300 ms/model call). Client deps moved to the
  `openskydive[dexter]` extra. See `docs/DEXTER.md`.

### Real-world reliability and fast paths
- Added deterministic fast paths for xed Save As, Excalidraw transformer
  diagrams, explicit-site search result URLs (GitHub/DuckDuckGo/YouTube,
  preserving quoted multi-word queries), LibreOffice Calc A1 formulas,
  Writer `.odt` save, Impress `.odp` save with template-gallery
  windowclose dismissal, Evince PDF open, Files/Nemo rename, and Gmail
  compose. Default `max_steps` raised to 50 and navigation settle waits
  added before completion verification.
- Fixed X11 focus tracking for transient dialogs and same-app windows
  (Evince file chooser), asynchronous activity activation, drag coordinate
  aliases/validation, native-task filenames misparsed as URLs, LibreOffice
  launches via `--norestore` without touching recovery data, and
  creation-provenance false positives. Added learned recipes, named
  routines, per-app notes, takeover auto-resume, and independent real-world
  verification log `docs/REALWORLD-TESTS-2026-12-17.md`.

### Docs and tests
- Added `docs/FREEFALL-ANALYSIS.md` (Freefall architecture review and
  OpenSkydive comparison), `docs/FREEFALL-OPEN-PRS.md` (open-PR triage),
  `docs/GHIDRA-FREEFALL.md` (static Ghidra binary analysis),
  `docs/LOCAL-STT.md`, `docs/SPEED-OPTIMIZATION.md`, `docs/OLLAYA.md`,
  and `web/README.md` (web UI dev/build docs). Updated README, web
  README, benchmarks, and analysis docs.
- Added/expanded tests for speed changes, Hex STT, completion
  verification (unit + session integration), Ollaya/decider hardening,
  voice decider caching/dual predicates, web UI approvals/API races/
  verification streaming, replay validation, safety PR rules, and GUI
  summary formatting, real-world app fast paths, focus/dialog handling,
  and verifier escalation/strict recheck behavior. Fresh full headless
  suite: **1470 tests OK (skipped=43)** on 2026-12-17.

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
