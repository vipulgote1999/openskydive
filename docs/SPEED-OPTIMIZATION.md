# Speed optimization notes (click/navigation flows)

Local profiling + optimization pass for multi-step click/page-navigation
flows. All numbers below are **local synthetic/mock/fake-transport
measurements** (headless, Python 3.13 venv, 320×200/mock unless noted,
and a local `Xvfb :95` for X11-side spot checks); they are **not** live
LLM or OSWorld latency claims. Real model latency still dominates wall
time; this pass removes avoidable harness overhead around it.

Related docs: [`BENCHMARKS.md`](BENCHMARKS.md) (recorded runs and final
verification summary), [`LOCAL-STT.md`](LOCAL-STT.md) (local Hex STT
timings), and [`OLLAYA.md`](OLLAYA.md) (typed decision backend and its
pending live-model status).

## How the baseline was measured (before changes)

Scripts instrumented the real `AgentSession` event stream (perceived /
executed / overlay timestamps), the real `ActionExecutor` pacing sleeps,
`FrameProducer` frame intervals, `OpenAICompatibleProvider.plan_stream`
CPU time with 1920×1080 noise frames, a stateful fake Dexter websocket
with injected per-message delays, and a localhost `WebUiServer` SSE
client. The Freefall clone at `/tmp/opencode/freefall-analysis` was read
only for mechanism comparison (instant commands, streamed lines,
change-gated capture, decision backend, settle).

### 1. Executor pacing (`openskydive/input_backends.py`)

`ActionExecutor` sleeps `_BASE_DELAY[kind] / cursor_speed` **after** every
backend action, even though input backends are synchronous and the session
itself waits for a fresh frame. Baseline at cursor speed 1.0:

| action | old delay | new delay |
|---|---:|---:|
| move | 60 ms | 10 ms |
| click | 50 ms | 20 ms |
| double_click | 80 ms | 30 ms |
| right_click | 50 ms | 20 ms |
| drag | 120 ms | 50 ms |
| scroll | 40 ms | 15 ms |
| type | 30 ms | 10 ms |
| key | 40 ms | 15 ms |
| open_app | 250 ms | 50 ms |
| activate_window | 80 ms | 20 ms |
| wait | 20 ms (ignored seconds) | 0 ms (no pacing) |

A planned `move` + `click` therefore cost 110 ms of pure sleep per click
step; now 30 ms. `wait` actions never slept `seconds` before either; they
now skip the accidental 20 ms pacing entirely (still bounded by the
session's frame wait).

### 2. Default closed-loop session (fps 5, frame_wait_timeout 0.5, speed 1)

Synthetic desktop + deterministic mock planner (no model latency):

| flow | baseline | after | saved |
|---|---:|---:|---:|
| `open editor, circle the save button and type hello` | 601.7 ms | 216.7 ms | **-64%** |
| `click at 42,77` (move+click, mock planner) | 400.9 ms | 132.3 ms | **-67%** |
| same multi-step + 50 ms planner latency | 651.1 ms | 414.2 ms | **-36%** |
| instant `scroll down 2` | 40.6 ms | 15.5 ms | -62% |
| instant `click` | 51.2 ms | 20.6 ms | -60% |
| instant `type hello` | 30.6 ms | 10.6 ms | -65% |
| instant `press ctrl+l` | 41.2 ms | 15.9 ms | -61% |
| instant `open editor` | 252.1 ms | 51.4 ms | -80% |

Baseline breakdown of the first flow: 255 ms to the `open_app` executed
event (250 ms pacing + guard), then ~145 ms frame wait, 30 ms `type`
pacing, then another ~170 ms frame wait before planner-done. Frame waits
were the other half of per-step overhead: raw next-frame wait at fps 5 is
**200.2 ms median** (fps 10: 100.2 ms, fps 15: 66.8 ms, fps 30: 33.5 ms).

Recorded benchmark before → after (`scripts/benchmark.py`):

- default: `open-and-type` 0.286 s → 0.066 s, `click-coords` 0.112 s →
  0.041 s, `circle-and-type` 0.051 s → 0.041 s, `risky-denied` 0.021 s
  unchanged.
- scored: all 6/6 pass; `open-circle-type` 0.293 s → 0.082 s,
  `click-coords` 0.112 s → 0.041 s, `type-only` 0.031 s → 0.010 s,
  fixture-transport task 0.106 s → 0.047 s. Per-action latencies for
  click-coords `[60.6, 50.6] ms` → `[10.5, 20.4] ms`.
- reaction benchmark: median 52.7 ms / 1138.5 clicks/min → **22.5 ms /
  2665.5 clicks/min** (local zero-latency planner, not a model claim).

### 3. `plan_stream` redundant provider work

`OpenAICompatibleProvider.plan_stream` downscales and PNG/base64-encodes
every frame in the recent list on every call. The session appended a
frame every step, so 8 frames × PNG encode happened on each plan call
even when 7 frames overlapped the previous call and the desktop was
static.

Measured at 1920×1080 with incompressible noise frames (worst-case CPU):

- 8-frame `plan_stream`: **257.7 ms** per call (single downscale+PNG ~31
  ms; full-res PNG ~114 ms); payload 16.6 MB (noise upper bound).
- 1-frame `plan_stream`: **29.7 ms**, payload 2.08 MB.
- After cache + change-gating: cold 8-frame call 268 ms (first time
  only), **overlapping 8-frame warm call 60.4 ms** (only 1 new frame is
  encoded; cached base64 reused for the other 7), and a static-screen
  step passes **1 frame (~33 ms) instead of 8 identical frames**. The
  cache is a bounded (16-entry), lock-protected, **content-digest-keyed**
  map of encoded payloads (not frame identity/seq, never Frame
  references), cleared by `clear_caches()`/`close()` and task end. Real
  UI PNGs are much smaller than noise; the CPU-encoding shape is the
  point.

### 4. Dexter `_vla_plan` per-step session setup

Every grounding call used to open a websocket, run `config` → `view` →
`warmup` (probe forward pass) → `session_begin` → `instruction` → 12
`obs` (re-encoding each frame with Pillow resize+JPEG) → `session_end` →
close. With a stateful fake server injecting 30 ms connect + 15 ms
config + 15 ms view + 100 ms warmup + 10 ms session_ready + 1 ms/obs ack
+ 300 ms action + 10 ms session_end:

- cold first call: **507.1 ms** (setup included);
- reused connection warm call: **340.6 ms** — **~166 ms saved per later
  grounding step** in this scenario, plus eliminated connect/close and
  config/view/warmup roundtrips (`config`/`view`/`warmup` sent once,
  `session_begin`/`session_end` still per instruction). Sequential calls
  lease/reuse one idle connection; concurrent/abandoned calls open their
  own fresh sockets rather than sharing; stale sockets reconnect once.
- JPEG encoding cache: 1920×1080 noise resize+JPEG is ~28 ms per frame;
  overlapping frames across steps are now cache hits instead of being
  re-encoded. Cache keys are content digests + negotiated view geometry,
  locked and bounded to 16 entries; `clear_caches()`/`close()` drop them
  and `close()` closes idle/active sockets. Padding to 12 observations
  still reuses the last JPEG.

### 5. Web UI delivery / polling / SSE

Localhost `WebUiServer` with an SSE client: `POST /api/run` response
**2.1–2.8 ms**; delivered `event` SSE frame lag **~0.47 ms** after server
stamp. Event fan-out is queue push + immediate flush (no event polling);
the 200 ms state poller only watches external state fields (running,
listening level, speed, provider/model), not turn events. Web UI
transport is **not** the bottleneck for action latency. (UX gap: the UI
skips `perceived` events and has no explicit "planning/thinking" live
event during a seconds-long model call, so the model wait can look like
a freeze even though transport is sub-ms; see P1.)

### 6. X11 spot check on isolated Xvfb `:95` (never display `:0`)

`XlibFrameSource.grab` at 800×600: **4.6 ms median** (includes full-res
PNG encode in grab). `X11InputBackend` click (xdotool mousemove+click +
focus tracking) measured **~87 ms** subprocess time; with baseline 50 ms
pacing it was ~137 ms, with new 20 ms pacing **106.9 ms** total
(104.7 ms at speed 10 with 2 ms pacing). On X11 the external subprocess
dominates, but pacing reduction still removes ~30 ms per click.

## Findings (observed vs inferred)

**Observed (measured):**
- Per-step fixed pacing (`move`+`click` 110 ms, `open_app` 250 ms) and
  waiting out the 1/fps tick (median 200 ms at default fps 5) were the
  largest harness-side costs in multi-step click flows.
- `plan_stream` re-encoded every overlapping/duplicate recent frame on
  every call (8-frame 1080p noise encode 258 ms vs 1-frame 30 ms;
  16.6 MB noise payload vs 2.08 MB).
- Dexter reconnect + config/view/warmup was repeated every grounding
  call; fake-server warm reuse saves ~166 ms/call in injected-delay
  test; per-frame resize/JPEG re-encoding also repeated for overlapping
  frames.
- Web UI POST/SSE delivery is low-single-digit-ms and not a latency
  source.
- Planned `wait` actions never honored `seconds`; they only incurred a
  stray 20 ms executor pacing sleep.

**Inferred / not measured with a live model/GPU/server on this pass:**
- On real model flows, provider network/model latency still dominates;
  the 30–150 ms/step harness savings matter most in fast local/planned
  Dexter flows and in perceived snappiness, not in multi-second chat
  completions.
- Xlib full-res PNG encode at 1080p (~114 ms noise) runs in the producer
  thread every frame and likely costs CPU on real X11; not removed here
  because bench/live capture paths read `Frame.encoded`.
- Dexter warmup/probe forward pass on the real server is likely more
  expensive than the 100 ms injected delay (docs note a probe forward
  pass), so connection reuse should save more there.
- Freefall-style streamed command lines during model output and a
  parallel decision backend are absent here and remain the biggest
  structural gap for live-model latency.

## Implemented changes (this pass)

1. **`openskydive/input_backends.py`** — tuned `_BASE_DELAY` (above);
   `wait` is 0-delay; `ActionExecutor.execute` skips `_pace` when delay
   is 0. Cursor-speed scaling semantics preserved (`delay / speed`).
2. **`openskydive/frames.py`** — `FrameProducer.request_frame()` wakes the
   producer from its `1/fps` wait for an early capture; stop also wakes
   immediately.
3. **`openskydive/session.py`** — adaptive post-action frame wait:
   - if a newer frame already arrived during the action, use it
     immediately (no wait);
   - otherwise, after a desktop executor action that actually ran
     (`step_acted` is corrected to be desktop-only, excluding
     overlay/speak/annotate/wait), wait a short steer/stop-preemptible
     `post_action_settle_s` (default 0.05 s), polling for a newer frame
     during that settle and waking the producer for an early capture if
     none arrived;
   - `post_action_settle_s` is a `SessionConfig` field only (no CLI
     flag/env yet);
   - blocked/denied/guide-refused/dry-run steps keep the old cadence
     (no settle/early capture);
   - `wait` plans still don't block for `seconds` (old behavior) and no
     longer pay 20 ms pacing;
   - model-facing recent stream collapses consecutive pixel-identical
     frames (replaces tail with newest frame) so static screens send 1
     frame instead of N copies; changing frames keep motion history.
4. **`openskydive/providers.py`** —
   - `OpenAICompatibleProvider`: bounded 16-entry, lock-protected LRU of
     downscaled PNG base64 keyed by frame **content digest** (pixels/
     encoded bytes + dimensions + max width), not frame identity/seq;
     `plan`/`plan_task`/`plan_stream` reuse it; `clear_caches()`/`close()`
     drop it and writes after close are refused.
   - `DexterProvider`: leased persistent websocket + negotiated
     config/view + warmup reused across sequential `_vla_plan` calls;
     concurrent/abandoned calls open fresh sockets; content-digest + view
     geometry JPEG cache (16-entry); resolution changes reconnect; stale
     reused connection drops and retries once fresh; `session_end`
     failure drops the connection; wrappers forward
     `clear_caches()`/`close()`; public `close()` closes idle/active
     sockets.
5. **Tests** — updated pacing-value assertions to derive from
   `_BASE_DELAY`; added cursor-speed scaling + wait-no-pacing tests
   (`tests/test_input_backends.py`), early-frame wake test
   (`tests/test_frames.py`), adaptive frame-request and static-stream
   dedupe tests (`tests/test_session.py`), plan_stream cache test and
   Dexter reuse/stale-reconnect/resolution-change/close behavior tests
   (`tests/test_providers.py`), activate_window pacing assertion
   (`tests/test_window_action.py`), plus desktop-only `step_acted` and
   provider `clear_caches` tests (`tests/test_verify_session.py`).

Verification: focused suites pass; fresh full headless suite
`env -u DISPLAY -u WAYLAND_DISPLAY .../python -m unittest discover -s tests -q`
passes: **793 tests OK (skipped=42)** (2026-12-16; supersedes the earlier
583-test snapshot as more verification/STT/Ollaya tests landed).
During the speed pass, `scripts/benchmark.py` and
`scripts/benchmark.py --scored` both passed ALL PASS (scored 6/6); see
[`BENCHMARKS.md`](BENCHMARKS.md) for recorded results.

Note: completion verification is now integrated as an optional session
gate (`openskydive/verify.py`, default off; see
[`BENCHMARKS.md`](BENCHMARKS.md) and README). It is not a parallel
streaming planner: when `--verify openai-compatible[:model]` is
configured, the synchronous verifier adds one model round-trip per
completion check (and can retry); when off, there is no added latency.
The typed decision layer (local/OpenAI-compatible/Ollaya) still gates
`--voice-stream` addressing/intent rather than the main planner.

## Risks / tradeoffs of implemented changes

- **`post_action_settle_s=0.05`**: a slow app/page may still render after
  the early-captured frame; baseline already did not wait for change
  (just the next tick), but worst-case reaction time was up to 200 ms at
  fps 5 and is now ~50 ms + capture. Currently tunable only via
  `SessionConfig` (no CLI flag/env yet); adjust there if live testing
  shows clicks landing before a transition. Steer/stop still preempt
  immediately and `frame_wait_timeout` remains the upper bound. Only
  real desktop executor actions trigger settle/early capture
  (`step_acted` is desktop-only; overlay/speak/wait/annotate do not).
- **Lower pacing**: UIs that rely on hover/transition settle between
  synthetic events get less breathing room; backends are synchronous
  and `cursor_speed` still scales delays. Low risk for click/nav flows;
  lower `cursor_speed` (e.g. 0.25, slower/easier to follow) or restore
  individual pacing values if a live app regresses.
- **Dexter persistent connection**: one provider keeps at most one idle
  server connection/session between sequential calls; concurrent or
  abandoned calls open fresh sockets instead of sharing. Stale/closed
  connections reconnect once transparently; `close()` explicitly closes
  idle and active sockets. This depends on the upstream single-client
  assumption and is revalidated by stale-reconnect tests.
- **Dedupe/caches**: static frames collapse; continuously animating
  screens still pass up to `stream_frames` frames (unchanged). Caches
  are bounded by **entry count** (16 PNG base64 entries, 16 JPEG
  entries), not a byte-size cap, lock-protected, content-digest keyed
  (no Frame references), in-memory only, and cleared by
  `clear_caches()`/`close()` and at task end; privacy default unchanged.

## Remaining optimization plan

### P0 (next, high impact; larger changes)

1. **Token/line-streamed planner execution** (Freefall's core speed
   idea): parse completed command lines from streaming provider output
   and execute/guard them as they arrive while the model is still
   writing, with a StreamGuard for ordering/divergence/repeats; fall back
   to whole-list parse for non-streaming providers. **Impact:** removes
   "wait for full reply" latency on multi-step plans; **Risk:** high
   safety/ordering/steer complexity; **Tradeoff:** needs provider
   streaming support and careful cancellation/stop semantics.
2. **Change-gated capture at the producer + heartbeat** (Freefall
   equivalent): only publish changed frames (thumbnail diff) with a
   heartbeat (e.g. 2 s), and optionally skip capture/PNG on unchanged
   screens. **Impact:** lower CPU/network and frame history noise on
   static pages; **Risk:** missed subtle changes / test expectations on
   `frames_produced`; **Tradeoff:** needs diff threshold tuning and
   heartbeat semantics.
3. **Parallel/typed decision backend for step-done/risk/replan**:
   optional `decider` is still wired to voice addressing/intent only
   (Ollaya/local/OpenAI-compatible backends), and safety `score()` stays
   local/fast. Completion verification is now integrated as an optional
   post-claim session gate (`verify.py`: heuristic/local or synchronous
   OpenAI-compatible screenshot verifier), but it is not an inline
   parallel decision check: the OpenAI-compatible verifier adds one model
   round-trip per completion check (and retries) only when configured.
   **Impact:** typed local/parallel checks could short-circuit done/risky
   decisions alongside the planner; **Risk:** fail-closed safety and
   false-done risk; **Tradeoff:** extra model call/quota unless local,
   and live Ollaya serving is still pending model download/pull
   (`OLLAYA.md`).

### P1 (medium impact, lower risk)

4. **Lazy / cached PNG encoding in XlibFrameSource**: avoid encoding
   full-res PNG every grab when callers only need pixels/downscaled
   model image (keep `encoded` for retain/live benchmark via lazy
   property or only encode when width <= image_max_width). **Impact:**
   removes ~30–110 ms/frame CPU on 1080p X11; **Risk:** live bench/tests
   read `Frame.encoded` directly; **Tradeoff:** lazy API change.
5. **Tune default stream frame count/adaptive history for moving
   screens**: static screens already dedupe to 1; animated pages still
   send up to 8 frames. Evaluate fewer frames or only changed-region
   context for noisy/animated pages. **Impact:** smaller payload/model
   cost per step; **Risk:** accuracy/motion-context regression;
   **Tradeoff:** needs live-model A/B (existing live n=1 measurements
   were variance-dominated).
6. **Web UI perceived-latency polish**: emit/display a live
   "planning/thinking" event from the session around provider calls
   (currently `perceived` is skipped by `_EVENT_SKIP`), and consider
   event-driven listening-level updates instead of 200 ms state poller.
   **Impact:** seconds-long model calls feel responsive; **Risk:** event
   volume/UI noise; **Tradeoff:** small UI/server changes.
7. **Expose settle/pacing knobs** (optional `--post-action-settle-s` /
   env) if live desktop testing wants slower apps to settle longer
   without editing config.

### P2 (later / opt-in ideas)

8. **Opt-in faster default tier**: raise default `fps` (e.g. 10/15) or
   adaptive fps tied to action activity; measured raw next-frame wait is
   200 ms @5, 100 ms @10, 67 ms @15, but capture CPU scales with fps.
9. **Reuse Dexter instruction session across multiple grounding steps**
   (beyond connection/warmup): if upstream protocol confirms multiple
   instructions per session are safe, avoid per-step session_begin/end
   roundtrips too; keep fallback to per-session behavior.
10. **Overlap safety/pre-action checks with frame wait**: risk guard is
    local and fast now; if a remote decider is added for risk, start it
    as soon as the action is planned while the next frame is settling.
11. **Batch no-op/key sequences** (e.g., multi-key shortcuts) and avoid
    extra provider empty-plan calls after obvious completion (careful:
    preserves verification semantics).
12. **Six-clock telemetry** (observation/transport/inference/dispatch/
    app_response/feedback JSONL, as in Freefall) to attribute live
    latency automatically per action instead of ad-hoc scripts.
