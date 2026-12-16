# OpenSkydive continuous-improvement ROADMAP

Loop discipline (per the active goal): parallel research tracks → this
plan → build something BIG → verify (tests + live proof) → small atomic
commits pushed to the public repo → SPEC.md updated → next loop. The
loop has no end and no stopping criteria except the user's explicit stop.

## Loop 0 — parallel audit (done, this commit)

Tracks dispatched in parallel and integrated here:

- **A. SPEC audit:** remaining partial/not-done = F2 voice partial
  (realtime audio-tokens not-done), F3 early action not-done, F4 Wayland
  partial, F6 voice restyling not-done, F7 global X11 grab not-done,
  F11 ML safety classifiers not-done, F13 tiers not-done, F14 benchmarks
  not-done, E8 live Dexter serve partial.
- **B. Upstream:** `saadkamal/opensky` (MIT, actively pushed) remains the
  prior-art GUI; `Steelman-Labs/dexter` (Apache-2.0) client/server/MCP is
  the integration surface for Dexter-1 (our bridge targets it).
- **C. Host feasibility (this machine):** `weston` present but no
  wlroots tools; **sway 1.10.1 + foot 1.27 are installable** from the
  Termux x11 repo (aarch64) → headless wlroots capture/input is
  attemptable. `/dev/uinput` → Permission denied → `ydotool` input is
  evidence-blocked here; `wtype` (virtual-keyboard protocol) is the
  candidate path. `libX11.so`/`libXtst.so`/`libXi.so` present → an
  XRecord-based global key watcher via ctypes is attemptable.
- **D. Benchmark baseline:** synthetic 320×200 frame grab ≈ 19 ms median
  (pure-Python pixel loops) — optimisation target ≤5 ms. Session has no
  per-step timing metrics today — add them before optimising performers.

## Loop 1 — BIG: global stop + Wayland live (next)

1. **Global Esc-Esc (F7 upgrade):** XRecord ctypes watcher (passive,
   unfocused) with graceful fallback; live proof = xdotool Escape×2
   stops a session while another window has focus under Xvfb.
2. **Wayland live (F4 upgrade):** install sway+foot(+grim/wtype if
   packaged); headless sway (`WLR_BACKENDS=headless`), capture via grim
   or the screencopy path, input via wtype into foot; gated live tests
   mirroring the X11 xterm proof. ydotool closed with /dev/uinput
   evidence if it fails.
3. SPEC F4/F7 re-labelled from these proofs.

## Loop 2 — BIG: streaming voice + early action (F2/F3)

- Streaming STT transport: external command emitting partial
  transcripts line-by-line on stdout; session starts the first step on
  a stable partial (heuristic prefix) before the final transcript.
- Overlay restyle commands (F6): `/overlay bg … fg …` + voice phrase
  mapping to concrete settings.
- Tests: fake streaming STT subprocess; partial-trigger timing test.

## Loop 3 — BIG: backends you can actually run + benchmarks (F14/E8)

- `scripts/dexter_bridge.py`: preset bridge driving a locally installed
  Steelman dexter client (env `OPENSKYDIVE_DEXTER_CMD`), documented
  setup; live GPU inference stays partial (hardware-blocked, evidenced).
- `scripts/mock_openai_server.py`: local OpenAI-compatible fixture
  server; end-to-end CLI run against it with a real HTTP socket.
- Benchmark/task suite (`scripts/benchmark.py` + tasks): scripted
  synthetic and Xvfb-xterm tasks with pass scoring, per-step latency
  percentiles (perceive/plan/act), synthetic-frame optimisation
  (row-template caching) measured before/after.
- Packaging: wheel+sdist build verification from a clean clone.

## Loop 4+ — repeat forever

Re-audit SPEC after every loop; pick the next-biggest gap; dispatch
parallel tracks (upstream changes, compositor/protocol probes,
benchmark regressions, packaging); always land something big; never
stop except on the user's explicit stop instruction.

## Loop 4 — overlay restyling (done, ongoing cycle)

F6 closed: `overlay_style` actions (bg/fg/font_size, validated),
mock phrase parsing (“make the background red, text color white and
the text bigger”), session dispatch to Tk/headless `set_style`, REPL
`/overlay`. Commits cf0960c, 1c627b0 + this docs update.

## Loop 5 — provider fallback chain (done, ongoing cycle)

`--backend fallback`: configured real providers (OpenAI-compatible,
Dexter) tried in order per step, mock last; failures collected and
surfaced, first success wins. Commit efd7759 + this docs update.

## Loop 6 — packaging completeness (done, ongoing cycle)

`MANIFEST.in` now includes scripts/tests/docs/Makefile in the sdist;
verified by building sdist+wheel with `python -m build` (wheel built
from the sdist) and inspecting contents.

## Loop 7 — safety heuristics (done, ongoing cycle)

Guard now also flags (risky = confirm-or-deny): typed shell verbs
(rm/mv/dd/kill/chmod/nc/…), credential-word mentions, and URL/IP +
transfer-verb combinations. Plain URL typing stays allowed; blocked
patterns still take precedence. Commit af09276 + this docs update.

## Loop 8 — live X11 benchmark suite (done, ongoing cycle)

`scripts/benchmark.py --live`: scored real-desktop tasks (PNG capture,
two typed echo proofs into xterm, capture-after-typing) — ALL PASS
under Xvfb, recorded in docs/BENCHMARKS.md.

## Loop 9 — deadline + events export (done, ongoing cycle)

Per-instruction wall-clock budget (`--max-seconds`, stops with reason
"deadline") and opt-in `--events-json` JSONL export of text/timing
event records only (never frames/audio). Commits e32964a, 5e7073c +
this docs update.

## Loop 10 — live Wayland benchmark (done, ongoing cycle)

`scripts/benchmark.py --live-wayland`: scored wlroots tasks (grim PNG
capture, wtype-typed echo proof into foot, capture-after differs) —
ALL PASS under headless sway, recorded in docs/BENCHMARKS.md.

## Loop 11 — in-process X11 capture (done, ongoing cycle)

X11 capture now prefers libX11 `XGetImage` in-process (BGRA->RGB,
PNG-encoded; depth 24/32, tool fallback preserved): grab median
34.3 ms at 800x600 under Xvfb vs ~0.34 s per scrot-subprocess capture
in the earlier live benchmark; live suite ALL PASS. Recorded in
docs/BENCHMARKS.md.

## Loop 12 — Wayland notification overlay (done, ongoing cycle)

`WaylandOverlay` via `notify-send` (daemon-agnostic: mako/swaync/
dunst); text/annotations delivered as notifications, style
validated+stored. Termux mako build is blocked (no xproto or
sd-bus-provider packages; dunst in Termux is X11-only), so the notify
path was live-proven against X11 dunst under Xvfb (delivered=True,
screenshot 1491B -> 4928B). Recorded in docs/BENCHMARKS.md.

## Loop 13 — native layer-shell Wayland overlay (done, ongoing cycle)

`LayerShellOverlay` via gtk-layer-shell ctypes (top-layer surface,
label text/annotations, Gtk CSS styling), socket-guarded gtk_init;
preferred in resolve auto under WAYLAND_DISPLAY with notify-send
fallback. Live-verified under headless sway (prototype screenshot
2759B -> 5639B; gated live test passes). Recorded in BENCHMARKS.

## Loop 14 — selectable X11 screen (done, ongoing cycle)

`OPENSKYDIVE_X11_SCREEN=N` / `XlibFrameSource(screen_index=N)` captures
a chosen X11 output (XRootWindow + screen-count guard); invalid env
is a clear BackendUnavailable. Live-verified 640x480 second-screen
geometry under a 2-screen Xvfb. Recorded in docs/BENCHMARKS.md.

## Loop 15 — Wayland named output + portal probe (done, ongoing cycle)

`OPENSKYDIVE_WAYLAND_OUTPUT` selects the grim output (`grim -o`);
live-verified under headless sway (HEADLESS-1 named capture, suite
ALL PASS). Portal screencast probed and evidence-blocked on Termux:
no backend .portal files shipped, pipewire dbus lib fails to load,
CreateSession returns UnknownMethod (no ScreenCast interface).
Recorded in docs/BENCHMARKS.md; grim capture remains the wlroots path.

## Loop 16 — operator responsiveness (done, ongoing cycle)

Stricter early action (verb+object before the first step),
`OPENSKYDIVE_PROVIDER_TIMEOUT` wired into OpenAI-compatible and
Dexter providers (invalid values are clear ProviderErrors), and
REPL stdin type-ahead: lines typed while an instruction runs queue
and execute next; `--events-json` now also accumulates in the REPL.

## Loop 17 — per-plan provider timeout (done, ongoing cycle)

`--provider-timeout-s` bounds each planner call on a daemon thread:
a hung backend stops the instruction with reason
"provider-timeout" instead of stalling forever (late results
dropped). Distinct from Loop 16's per-HTTP-request
`OPENSKYDIVE_PROVIDER_TIMEOUT`.

## Loop 18 — accumulating voice lookahead (done, ongoing cycle)

`--voice-stream` now executes one lookahead step per NEW actionable
partial (verb+object, de-duped) as the stream arrives, instead of a
single first step; the final transcript continues only if it adds
something after the last acted partial.

## Loop 19 — spoken action announcements (done, ongoing cycle)

`--announce` speaks each executed action via the TTS backend
(text-only events without a TTS tool), for hands-free operation;
off by default, speak-actions themselves are not double-announced.

## Loop 20 — fixture-server HTTP latency in benchmark (done, ongoing cycle)

Local benchmark now measures median OpenAI-compatible `plan()`
latency over a real localhost socket against the shipped
mock_openai_server fixture (frame PNG encode + HTTP + mock planning),
recorded in docs/BENCHMARKS.md.

## Loop 21 — deterministic risk scoring (done, ongoing cycle)

`SafetyGuard.score()` returns 0-100 with reasons mirroring the
check() categories (blocked=100 … plain=0); executed-action events
record `risk=<score>` (visible in demo output and `--events-json`).
ML classifiers remain not-done.

## Loop 22 — pure-Python wlvirtual fallback (done, ongoing cycle)

Wayland typing now works with no external input binary: a direct
zwp_virtual_keyboard_v1 client (generated xkb keymap via
libxkbcommon, raw evdev keycodes — live-proven typing into foot
under headless sway). Backend preference: ydotool > wtype >
wlvirtual; pointer input still needs ydotool. Recorded in
BENCHMARKS.

## Loop 23 — pure-Python virtual pointer (done, ongoing cycle)

Wayland pointer input now works with no external binary: a
direct zwlr_virtual_pointer_v1 client (relative motion from a
tracked position, button/axis events) backs the input backend
whenever ydotool is absent. Live-verified by click focus-transfer
between two foot windows under headless sway; recorded in
BENCHMARKS.

## Loop 24 — wlpointer drag/scroll live proof (scroll done, drag evidence-blocked)

Scroll and click focus-transfer live-verified under headless sway.
Drag was attempted four ways (titlebar single-jump, incremental +
settle under default config, $mod+drag, sync-ordered $mod+drag);
the floating window never moves and wlroots logs stray button
release / keyboard_leave warnings — the grab does not engage for
virtual devices in this headless setup. Absolute motion
(motion_absolute via wl_output extent) and incremental drag steps
landed regardless; the drag test is gated behind
OPENSKYDIVE_LIVE_WLPOINTER_DRAG=1. Recorded in BENCHMARKS.

## Loop 25 — portal-wlr from-source build + screencast probe (evidence-blocked)

Built portal-wlr from source on Termux (local basu/inih staging
prefix; basu patches: getent shim, Android strerror_r, issetugid
fallback, stale attach-event syms removed; xdpw memfd shm patch):
v0.9.0 backend fails init (no ext_image_copy_capture on sway/
wlroots 0.18), v0.8.5 also fails screencast init under headless
sway despite advertised zwlr_screencopy_manager_v1 v3. Frontend
CreateSession returns UnknownMethod (no ScreenCast interface).
Landed `scripts/portal_probe.py` (gdbus, no PyGObject) so the probe
is reproducible anywhere; portal capture remains evidence-blocked
here, grim remains the wlroots capture route. Recorded in BENCHMARKS.

## Loop 26 — drag approach investigated (evidence-blocked, improvement landed)

Incremental titlebar approach + settle dwell (debug script against
repo client, default sway config) still does not engage a drag
Grab: floating window rect unchanged. `drag()` now approaches the
grab point in <=40px steps with a 0.2s settle before pressing
(more physical pointer behaviour generally); the gated drag test
remains behind OPENSKYDIVE_LIVE_WLPOINTER_DRAG=1.

## Loop 25 addendum — direct impl session creation (done, ongoing cycle)

With the config at the correct path
(`xdg-desktop-portal-wlr/config`, not `config.ini`) using
`chooser_type=dmenu`, `chooser_cmd=head -1` and
`output_name=HEADLESS-1`, the source-built v0.8.5 backend
initializes shm-only screencast and direct impl
CreateSession+SelectSources both succeed (response 0). The
frontend still denies on Android (`AccessDenied` opening
`/proc/<pid>/root`), so direct impl calls via
`scripts/portal_probe.py` are the proven path here; `Start`
(actual capture) remains the next portal step.

## Loop 27 — portal screencast Start proven (done, ongoing cycle)

Direct-impl `Start` now succeeds against the source-built
portal-wlr v0.8.5 backend (shm-only patch): response 0 with a
PipeWire stream (node 31, 1280x720, source_type 1) created under
headless sway, after CreateSession+SelectSources also succeed.
The frontend still denies on Android (`/proc/<pid>/root`
AccessDenied), and consuming frames from the PipeWire node is the
next step. Recorded in BENCHMARKS.

## Loop 28 — portal frame capture via gst pipewiresrc (done, ongoing cycle)

Frame consumption proven end-to-end: direct-impl session Start
creates a PipeWire stream; with WirePlumber running as session
manager (it creates the link), `gst-launch pipewiresrc path=<node>`
captures a valid PNG frame (5395B, 1280x720). The probe gained
`--capture` (gst argv as separate tokens); the GStreamer plugin
itself is built from PipeWire source (see BUILDING-TOOLS).

## Loop 29 — PortalFrameSource productized (done, ongoing cycle)

The Loop25-28 portal chain is now a library backend:
`PortalFrameSource` (direct impl session via gdbus, gst
pipewiresrc frame capture to transient PNG, in-memory Frame)
behind `--display-backend portal`, with Wayland input backends
for control and portal as grim fallback in auto mode.

## Loop 30 — risk scorer v2 tiers (done, ongoing cycle)

`SafetyGuard.score()` gains tiers: IP-literal transfers and
credential+transfer combinations score 70, command substitution
in typed text scores 60 and is now also denied pending review by
`check()`. Drag gained a sixth failed strategy (relative motion
while held, after absolute approach + dwell) and remains gated
behind OPENSKYDIVE_LIVE_WLPOINTER_DRAG=1.

## Loop 31 — events-json replay tool (done, ongoing cycle)

`scripts/replay_events.py` deterministically re-runs recorded
instructions on the synthetic+mock backend and diffs executed/
overlay actions (exit 0 iff all match). Events records now carry
`result_index` so multi-instruction files (REPL/voice-stream)
group correctly.

## Loop 32 — streaming portal frame source (done, ongoing cycle)

`PortalFrameSource` now streams from one persistent gst pipeline
(pipewiresrc -> videoconvert -> pngenc -> fdsink) and parses PNG
frames from the pipe (chunk-walking splitter), instead of spawning
gst-launch per grab. Live-verified: two grabs from one pipeline
under headless sway (second frame after induced damage, since
screencopy delivery is damage-driven). Recorded in BENCHMARKS.

## Loop 33 — portal perceive→act→perceive agent loop (done, ongoing cycle)

End-to-end on the portal path under headless sway: PortalFrameSource
grabs a PNG, wlvirtual types an echo proof into foot (file created),
and the next portal frame differs — perception, action, and
re-perception all through the direct-impl portal + pure-Python
Wayland input stack. Recorded in BENCHMARKS.

## Loop 34 — session-driven portal loop (done, ongoing cycle)

A full AgentSession perceive→act→perceive loop over
PortalFrameSource is live-verified under headless sway: portal
frame in, wlvirtual typing executes the mock-planned command in
foot, next portal frame shows the result. Supporting fixes:
configurable first-frame timeout for slow sources, mock type
actions capture dotted paths and terminate with newline.

## Loop 35 — seed-trained naive-Bayes risk signal (done, ongoing cycle)

`SafetyGuard.ml_risk()` scores typed text with a tiny embedded-
corpus naive-Bayes classifier (Laplace smoothing, stdlib only);
executed type/key events record `ml=<probability>` alongside the
deterministic risk score. Honest scope: seed-trained toy model,
not production ML (F11 remains partial).

## Loop 36 — X11 incremental drag live-verified (done, ongoing cycle)

Control experiment isolating the Wayland drag failure: under
Xvfb+openbox, xdotool drag with streamed incremental motions
(+settle before/after) moves an xterm window exactly (+120,+80),
while the backend's previous single-jump drag did not engage the
WM grab. `X11InputBackend.drag()` now streams <=20px steps with
sleeps. Wayland virtual-pointer drag remains gated/evidence-blocked
(six strategies); X11 drag is proven. Recorded in BENCHMARKS.

## Loop 37 — sway IPC drag fallback (done, ongoing cycle)

Wayland backend `drag()` now falls back to sway IPC relative
moves (`[con_id=N] move right/down <px> px` on the container
containing the grab point) when ydotool is absent and SWAYSOCK is
set — a sixth strategy that actually engages: live-verified
window move under headless sway via `WaylandInputBackend().drag()`.
Pointer-grab drag remains gated/evidence-blocked; IPC move is the
proven sway path.

## Loop 38 — Dexter probe + live session benchmark (done, ongoing cycle)

`--backend dexter` now fails fast at resolve time when its WS
server is unreachable (clear ProviderError; cmd-transport and
injected transports skip the probe). The local benchmark gained
`--live-session`: a full portal perceive→act→perceive session
loop with recorded step latency (see BENCHMARKS).

## Loop 39 — realtime audio provider adapter (done, ongoing cycle)

`RealtimeAudioProvider` sends audio chunks/text as Realtime-style
events through an injectable transport (websockets default) and
maps function-call responses back to Actions, skipping malformed
arguments. Fake-transport proven; a real endpoint still needs an
API key + network, so F2 remains partial.

## Loop 40 — live X11 session benchmark (done, ongoing cycle)

`scripts/benchmark.py --live-x11-session` runs a full AgentSession
loop over the X11 path (xlib capture -> xdotool type into xterm ->
re-perceive) and records elapsed/step latency; live-verified PASS
under Xvfb (step median dominated by the 1fps producer cadence).
Recorded in BENCHMARKS.

## Loop 41 — realtime session integration + Dexter CPU probe (done, ongoing cycle)

The realtime-audio adapter now drives a full AgentSession loop
(fake transport function-call click executed, then planner-done).
Dexter server probe: its runner passes the device string to
`torch.device(device)` generically (config.py also has an MLX
path), so a CPU device is code-supported but undocumented upstream
(README shows only mlx/cuda launches); inference still not attempted
here (4.4GB weights + torch runtime impractical in this env).

## Loop 42 — ML risk scorer v2 (done, ongoing cycle)

The naive-Bayes scorer now uses word tokens (weighted x2) plus
character trigrams, so unseen variants of seed words (e.g.
'backups' vs 'backup') inherit risk signal. Still a tiny
seed-trained toy model — production ML remains not-done (F11).

## Loop 43 — dexter bridge latency in benchmark (done, ongoing cycle)

The local benchmark now also measures median Dexter bridge
`plan()` latency over the shipped simulated-bridge subprocess
(cmd transport), completing the provider-latency matrix alongside
fixture HTTP and live session modes. Recorded in BENCHMARKS.

## Loop 44 — replay fidelity (done, ongoing cycle)

Events-json records now carry structured `action_args`, and
replay matching also compares denied/blocked action lists (not
just executed/overlay), so recorded safety decisions must
reproduce exactly to pass. Loop-31 replay tooling, hardened.

## Loop 45 — replay strict structured comparison (done, ongoing cycle)

Replay matching now also compares structured `action_args`
(recorded via Loop 44 events) when present in the recording:
tampering with recorded args alone now fails the replay even if
describe strings still match. Legacy recordings without
`action_args` still compare by describe strings.

## Loop 46 — NB scorer v3 bigrams + expanded corpus (done, ongoing cycle)

`ml_risk` features now include word bigrams alongside weighted
word tokens and char trigrams, and the seed corpora grew by four
phrases per class. Unseen combinations (e.g. 'send the secret
token') inherit signal from their bigrams. Still a tiny toy
model — production ML remains not-done (F11).

## Loop 47 — audio-driven session step (done, ongoing cycle)

`AgentSession.run_audio_instruction()` plans from audio chunks
via `provider.plan_from_audio()` against the current frame and
executes the first returned action through the normal
guard/executor path (audio itself never recorded in events).
Fake-transport proven at session level; a real realtime endpoint
still needs an API key + network (F2 remains partial).

## Loop 48 — streaming audio chunk source (done, ongoing cycle)

`StreamingAudioChunkSource` reads raw audio chunks from an
external recorder subprocess into a queue; a session test drives
`run_audio_instruction` end-to-end (fake recorder -> chunks ->
realtime provider fake transport -> executed click). Real mic /
realtime endpoint still unverified (F2 remains partial).

## Loop 49 — CLI voice-audio-stream mode (done, ongoing cycle)

`--voice-audio-stream` wires the streaming audio chunk source
(OPENSKYDIVE_RECORD_STREAM_CMD) into `run_audio_instruction`
with the realtime-audio backend: one guarded audio step per
invocation, events-json supported. Missing/failing recorders are
clear exit-2 errors; a real realtime endpoint still needs an
API key + network (F2 remains partial).

## Loop 50 — NB scorer v4 + Dexter cmd timeout (done, ongoing cycle)

`ml_risk` adds character 4-gram features alongside words/bigrams/
trigrams, and the Dexter cmd transport now honours
`OPENSKYDIVE_PROVIDER_TIMEOUT` like the WS transport (timeout
tested with a sleeping fake bridge). Still a tiny seed-trained
toy model — production ML remains not-done (F11).

## Loop 51 — wlpointer multi-output extent (done, ongoing cycle)

The virtual pointer now binds every wl_output (v4 name+mode
events), tracks per-output sizes, and selects the extent from
`OPENSKYDIVE_WAYLAND_OUTPUT` (or the first output) — absolute
motion no longer assumes a single 1280x720 display.

## Loop 52 — replay strictness v2 + realtime timeout (done, ongoing cycle)

Replay matching now also compares denied/blocked structured
`action_args` (tampering recorded denied args alone fails replay),
and the realtime-audio WS transport honours
`OPENSKYDIVE_PROVIDER_TIMEOUT` like the other providers.

## Loop 53 — NB scorer v5 (done, ongoing cycle)

`ml_risk` gains char 5-gram features and eight more seed phrases
per class (24/class total). Unseen variants still inherit signal
via shared n-grams. Still a tiny toy model — production ML
remains not-done (F11).

## Loop 54 — portal HTTP-provider session loop (done, ongoing cycle)

A full AgentSession over PortalFrameSource driven by
OpenAICompatibleProvider against the shipped fixture server on a
real localhost socket typed an echo proof into foot via wlvirtual
(live-verified; 122s incl. slow first-frame linking). Portal
default capture timeout raised 15s->30s after the measured slow
first-link on this host.

## Loop 55 — live portal HTTP-session benchmark (done, ongoing cycle)

`scripts/benchmark.py --live-portal-http-session` measures the
full portal session loop driven by the fixture HTTP provider on
a real socket (perceive -> HTTP plan -> wlvirtual type ->
re-perceive), complementing the mock-provider live-session mode.

## Loop 56 — history-aware HTTP planning (done, ongoing cycle)

`OpenAICompatibleProvider.plan` now sends the last 10
 executed-action descriptions as prior assistant turns (bounded;
final user instruction+image message unchanged), so multi-step
HTTP planning no longer re-derives progress from the screen alone.

## Loop 57 — realtime history awareness (done, ongoing cycle)

`RealtimeAudioProvider` sends the last 10 executed-action
descriptions as a `Previous actions:` conversation item in both
`plan` and `plan_from_audio` (only when history is non-empty, so
empty-history event streams are unchanged).

## Loop 58 — live X11 HTTP-session benchmark (done, ongoing cycle)

`scripts/benchmark.py --live-x11-http-session` completes the live
provider x desktop matrix (mock/HTTP x portal/X11): the fixture
HTTP provider drives an xlib-capture/xdotool AgentSession against
xterm with a proof file, 3-step cap for the stateless fixture.

## Loop 59 — dexter-session benchmark (done, ongoing cycle)

`scripts/benchmark.py --dexter-session` drives a full
AgentSession through DexterProvider over the shipped
dexter_bridge subprocess (target move gesture executed on the synthetic
desktop), closing the session-level Dexter gap beyond the
provider-level latency measure.

## Loop 60 — dexter gesture coalescing + live portal dexter session (done, ongoing cycle)

`gestures_to_actions` drops a move immediately before a
click/double/right-click at identical coords (executors position
the pointer for the click), so one-action-per-frame sessions
advance Dexter chunks correctly. A gated live test drives a
portal session via the shipped bridge and transfers foot focus
with the coalesced click.

## Loop 61 — realtime-session benchmark (done, ongoing cycle)

`scripts/benchmark.py --realtime-session` measures the audio-step
session path (chunks -> RealtimeAudioProvider fake transport ->
click executed) — the last provider without a benchmark mode.

## Loop 62 — live X11 dexter session (done, ongoing cycle)

A gated X11 test drives an AgentSession via DexterProvider
(shipped bridge) over xlib capture/xdotool input: the coalesced
click at the first xterm's center transfers focus from the second
xterm (xdotool `getactivewindow`), completing the Dexter live
matrix (synthetic + portal + X11).

## Loop 63 — live portal realtime audio session (done, ongoing cycle)

A gated test drives `run_audio_instruction` over PortalFrameSource
with recorder chunks from StreamingAudioChunkSource and a fake
realtime transport: the returned click executes via wlvirtual and
transfers foot focus (sway node id), proving the audio-driven
live path with a fake transport (real endpoint still unverified).

## Loop 64 — live X11 realtime audio session (done, ongoing cycle)

A gated X11 test drives `run_audio_instruction` over xlib capture
with recorder chunks (fake realtime transport): the click executes
via xdotool and transfers xterm focus — completing the realtime
live matrix (synthetic + portal + X11) with fake transports.

## Loop 65 — live portal voice-stream early action (done, ongoing cycle)

A gated portal test acts on the first actionable STT partial
(fake STT process holds the final line 30s; never consumed) and
the typed echo proof lands in foot via wlvirtual — F3 early
action proven on a real desktop path, not only headless.

## Loop 66 — live X11 voice-stream early action (done, ongoing cycle)

Mirror of Loop 65 over X11: actionable STT partial acted on over
xlib capture/xdotool while the fake STT holds the final line 30s
(never consumed); echo proof lands in xterm.

## Loop 67 — NB scorer v6 (done, ongoing cycle)

`ml_risk` gains char 6-gram features and eight more seed phrases
per class (32/class total). Unseen variants still inherit signal
via shared n-grams. Still a tiny toy model — production ML
remains not-done (F11).

## Loop 68 — NB scorer v7 + fallback-session benchmark (done, ongoing cycle)

`ml_risk` gains char 7-gram features and eight more seed phrases
per class (40/class total), and `--fallback-session` measures a
full AgentSession loop through FallbackProvider with a failing
primary and mock last-resort.

## Loop 69 — release 0.2.0 (done, ongoing cycle)

Version bumped to 0.2.0 with a grouped CHANGELOG.md; clean-clone
verification (full suite, demo, pip entrypoint, secrets grep)
before tagging v0.2.0. The improvement loop itself continues
unchanged after the release.

## Loop 70 — live fallback portal session + NB scorer v8 (done, ongoing cycle)

A gated portal test proves the fallback chain live: the primary
HTTP endpoint is dead (connection refused) and the mock
last-resort types the echo proof into foot. `ml_risk` gains char
8-gram features and eight more seed phrases per class (48/class).

## Loop 71 — live X11 fallback session + NB scorer v9 (done, ongoing cycle)

Fallback chain live-verified over X11 too (dead HTTP primary ->
mock types into xterm), and `ml_risk` gains char 9-gram features
with eight more seed phrases per class (56/class total).

## Loop 72 — NB scorer v10 + live overlay restyle proof (done, ongoing cycle)

`ml_risk` gains char 10-gram features and eight more seed phrases
per class (64/class total), and a gated X11 test proves overlay
restyling visible in screenshots (bytes change after
`set_style(bg=#ff0000)`).

## Loop 73 — live layer-shell restyle proof + NB scorer v11 (done, ongoing cycle)

A gated Wayland test proves layer-shell overlay restyling
visible in grim captures (bytes change after `set_style`), and
`ml_risk` gains char 11-gram features with eight more seed
phrases per class (72/class total).

## Loop 74 — live layer-shell annotate proof + NB scorer v12 (done, ongoing cycle)

A gated Wayland test proves layer-shell annotate visible in grim
captures (bytes change show_text -> annotate), and `ml_risk`
gains char 12-gram features with eight more seed phrases per
class (80/class total).

## Loop 75 — live portal drag session + NB scorer v13 (done, ongoing cycle)

A gated portal test executes a stub-provider drag action through
the session loop: the sway-IPC backend path moves the foot
window (sway tree rects change). `ml_risk` gains char 13-gram
features with eight more seed phrases per class (88/class).

## Loop 76 — NB scorer v14 (done, ongoing cycle)

`ml_risk` gains char 14-gram features with eight more seed phrases
per class (96/class). Session-level X11 drag was probed this loop:
streamed titlebar drags do not engage this Termux openbox build
(no Titlebar Move binding in its defaults; Alt+client drags do
move windows) — backend drag semantics unchanged, recorded in
BENCHMARKS.

## Loop 77 — X11 Alt-drag opt-in + NB scorer v15 (done, ongoing cycle)

`X11InputBackend.drag` honours `OPENSKYDIVE_X11_DRAG_ALT=1`
(hold Alt during the streamed drag for WMs without a titlebar
Move binding; off by default to preserve in-app drag semantics),
and `ml_risk` gains char 15-gram features with eight more seed
phrases per class (104/class).

## Permanently out of scope (unchanged)

macOS/Windows, proprietary OpenAI code/models/benchmark claims,
bundling weights/prebuilt binaries, bypassing Wayland security,
committing secrets, retaining frames/audio by default.
