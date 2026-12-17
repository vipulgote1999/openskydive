# OpenSkydive performance survey — 2026-12-17

Data source: rotated local event log `~/.local/state/openskydive/logs/events.jsonl.1`
(Dec 16 20:24 → Dec 17 13:25 UTC, ~154k events, 147 drive runs, 1.36 h wall).
The newer `events.jsonl` contains only idle voice-discovery chatter.

Method: joined `run_start`/`result`, `model_call` (provider and verifier separately),
`verify`, `action_end`, and `plan_result` events per `run_id`. “Recent real-provider”
= drive runs starting at/after 09:00Z with provider != `mock` (49 runs, 34.8 min).
Logs include intentionally failing/recovery experiments (27 of 65 recent runs ended
`unverified`), so aggregate shares include retry cost; the latest real run shows the
same bottleneck.

## Raw findings

### Wall-clock breakdown — recent real-provider sessions (49 runs, 2090 s)

| Component | Time | Share |
|---|---:|---:|
| Completion verification | 635 s | 30.4% |
| Explicit `wait` actions | 636 s | 30.5% |
| Planner LLM calls | 367 s | 17.6% |
| Verification settle / frame wait / capture overhead | 253 s | 12.1% |
| Desktop action execution | 183 s | 8.8% |
| Action delays | 14 s | 0.7% |

All 131 real-provider drive runs across the whole log: provider 35.4%,
verifier 22.2%, waits 20.5%, action execution 13.1%, residual 8.3%.

### Verification

- 97 recent verification attempts produced 189 verifier model calls (~1.95 per attempt):
  Ollaya D1 pre-check + LLM fallback/recheck.
- Ollaya rejected 73 of 97 recent attempts; 23 recent runs hit all 3 attempts.
- Ollaya latency: n=210 all-drive, total 508 s, avg 2.42 s, p50 0.66 s,
  p90 4.47 s, max 21.6 s; 13 errors/timeouts in all-drive. A timeout costs ~20 s
  before LLM fallback starts.
- LLM verifier: n=200, total 654 s, avg 3.27 s, p90 4.92 s, max 15.3 s.
- Example `run-2da05eced4d3` (latest real run, instruction `"I want you to"`):
  114.8 s total, 2 actions, provider 29.9 s, verifier 70.6 s (Ollaya 20.07 s timeout,
  19.53 s, 18.84 s; LLM 2.78 + 3.36 + 6.08 s), actions 0.13 s click + 1.0 s wait.
- Example `run-aacc279fe653` (Google Maps navigation): 112.1 s unverified; three
  Ollaya ~20 s timeouts + three LLM verifier calls.

### Explicit waits

- Recent: 328 `wait` actions, 636 s. Breakdown: 1 s ×148 =151 s; 3 s ×49 =150 s;
  2 s ×66 =136 s; 4 s ×18 =74 s; 8 s ×9 =73 s; 6 s ×4 =25 s.
- All-drive: 536 waits, 979 s.
- Deterministic fast paths include fixed sleeps: Impress ~24 s waits/attempt
  (8 s startup + 2+2 gallery + save waits); Writer ~17 s; Evince/Nemo/etc. also.
- Example successful Impress `run-ed23d496313b`: 59.4 s wall = 37.7 s waits +
  9.1 s verifier + 5.2 s planner + 2.9 s actions.

### Provider / planner calls

- Recent real-provider: 83 provider calls, 367 s, avg 4.43 s.
- All-drive provider OpenAI: n=395, 1608.5 s, avg 4.07 s, p50 3.64 s,
  p90 6.40 s, max 22.79 s.
- Recent request payloads: median serialized ~45,927 chars, max ~1,389,729 chars
  (base64 screenshots/frames included); request size is a latency/cost lever.
- Planned mode caches the plan: recent ~0.11 provider calls per `plan_result`,
  so it is not calling the LLM on every action; repeated cost comes from replans
  after verification rejection and from non-planned runs.
- Dexter missing/unreachable adds latency: 45 provider.dexter calls, 82 s total,
  avg 1.82 s, p90 1.62 s, max 44.5 s, with connection-refused failures adding 1–11 s.

### Desktop input actions

Recent real-provider action time by kind:

| Kind | Count | Total | Avg | Max |
|---|---:|---:|---:|---:|
| click | 160 | 20.0 s | 0.12 s | 0.20 s |
| type | 125 | 22.7 s | 0.18 s | 0.42 s |
| key | 314 | 12.9 s | 0.04 s | 0.12 s |
| open_app | 40 | 59.5 s | 1.49 s | 9.37 s (Impress) |
| drag | 56 | 63.0 s | 1.13 s | 1.82 s |
| open_url | 10 | 2.6 s | 0.26 s | 0.33 s |

Older logs contain 30–140 s `open_app` stalls from the previous gtk-launch/focus
behavior (427 s all-drive); current runs no longer show those 30 s hangs, max recent
is 9.37 s LibreOffice Impress startup.

## Preliminary bottleneck ranking

1. **Completion verification cost and retry loops** — fast D1 pre-check often
   rejects or times out, then LLM escalation runs sequentially; failed tasks repeat
   up to 3 full attempts.
2. **Fixed `wait` sleeps** — generous unconditional sleeps in fast paths and planner
   plans instead of event/readiness-based waiting.
3. **Planner model network time** — multi-second sequential LLM calls and large
   base64 payloads; repeated replans after rejected verification; unnecessary
   Dexter connection failures.
4. **Verification settle/frame capture residual** — 12% recent, partly fixed
   post-navigation settle (3.5 s) and frame-wait overhead.
5. **Input execution itself is not the problem** — click/key/type are near-instant;
   only drag streaming and LibreOffice launch startup are secondary.

## Async model calls — working hypothesis (to be completed by survey agent)

Async/concurrency alone cannot shorten the strict sequential critical path
`perceive → plan → act → perceive → verify` for a single task: a planner call must
finish before its action, and verification must finish before deciding completion.
However, concurrency can help where calls are independent:

- Speculatively run D1 and LLM verifier in parallel (especially when strict
  recheck is already required) and take/cancel the winner; or start LLM
  immediately after D1 timeout/circuit-breaker.
- Run overlay/capture/voice tasks without blocking model calls; cancellation on
  steer/stop.
- Avoid Dexter retry chains via per-run circuit breaker.
- Parallel multi-task execution is unsafe for shared desktop input without
  serialization; not recommended as a speedup mechanism.

Quantified target ranges and full design will be appended from the independent
survey agent.

## Async / concurrent model calls — does it help?

**Short answer:** async I/O by itself will not fix most of the slowdown because the
desktop agent loop is fundamentally sequential (`plan → act → observe → verify`).
Async/concurrency helps only where there are independent calls or blocking UI work
to overlap.

### Critical path

For one task, these steps must stay ordered:
1. planner call → parse/validate actions
2. execute desktop action (very fast: click ~0.12 s, type ~0.18 s, key ~0.04 s)
3. capture fresh frame
4. verifier call(s) → accept/reject/retry decision

Converting synchronous HTTP calls to `asyncio` without changing this order will
not reduce wall time materially; it mainly avoids blocking the UI/overlay thread
and makes cancellation/steering cleaner. Expected gain alone: **~0–10%** on a
single-task schedule (mostly responsiveness/stop latency).

### Where concurrency does help

1. **Hedged/parallel verification (biggest async win).**
   D1 is local; LLM verification is remote. Yet the code currently runs D1, waits
   for rejection/timeouts, then runs LLM sequentially. Recent 97 attempts produced
   189 calls (~1.95/attempt), meaning LLM is already needed on almost every attempt.
   - Run D1 and LLM concurrently when strict recheck is guaranteed (or start LLM
     as a hedge once D1 exceeds ~1–2 s).
   - If D1 finishes quickly and accepts, cancel the hedge; if D1 rejects/times out,
     reuse the in-flight LLM result.
   - Cap D1 timeout and trip a per-run circuit breaker after timeout.
   Expected: verifier per attempt falls from `D1 + LLM` (~2.6 + 3.5 s, or 20 s on
   timeout) to `max(D1_hedge, LLM)` (~3–4 s). ≈ **2–3 s saved per attempt**, plus
   **up to ~15–18 s saved per Ollaya timeout**; roughly **10–15% of recent wall**
   from parallelization alone, more when timeouts are frequent.
   Cost/risk: speculative LLM calls consume API budget when D1 would have accepted
   fast; hedge only after a short D1 delay or when strict recheck already requires
   LLM. Preserve fail-closed semantics: a timeout/error still requires LLM
   approval; never accept on timeout alone.

2. **Early-stop / fewer verification rounds.**
   Recent 23/49 multi-attempt runs hit 3 attempts; no-action or unchanged-screen
   plans were often re-planned and re-verified pointlessly. Detect no-progress
   (zero actions, unchanged frame, same plan) and stop after a bounded retry.
   This is not async-specific but bigger than async alone: saves **20–50 s per
   stuck run** and avoids repeating both planner and verifier calls.

3. **Dexter circuit breaker + async fallback.**
   When Dexter is down, each attempt pays a connection failure (recent/ all-drive
   Dexter calls: 82 s, failures up to 44 s) before falling back to the LLM-plan
   path. Probe once per run, cache unavailable state, and do not block planner
   retries on known-dead endpoints.

4. **Cancellation and responsiveness.**
   Async/background model calls allow Stop/steer/takeover to cancel waits
   immediately and let overlay/frame producer keep running. This does not shorten
   successful critical-path latency much, but removes stale work and improves
   perceived speed. Parallel multi-task execution is **not** recommended as a
   generic speedup: concurrent tasks share mouse/keyboard/X11 focus and would
   interfere; only read-only/indexing/verification work can safely parallelize.

### Realistic expected speedup

Baseline recent real-provider workload: 49 runs / 2090 s (34.8 min):
- Verification 30.4% (635 s)
- Explicit waits 30.5% (636 s)
- Planner 17.6% (367 s)
- Residual settle/frame 12.1% (253 s)
- Action execution 8.8% (183 s)

Estimated reductions (to validate with A/B runs; not yet measured in code):

| Change | Expected wall saving on recent workload | Typical task effect |
|---|---:|---:|
| Parallel/hedged verifier + D1 timeout/circuit breaker + adaptive retry | **15–25%** (≈5–9 min) | failed/stuck 60–115 s → ~20–40 s |
| Event-driven readiness waits replacing fixed sleeps (fast paths + navigation settle) | **15–25%** (≈5–9 min) | Impress 59 s → ~25–35 s; Writer ~50 s → ~25 s |
| Planner payload trim/cache + Dexter breaker + fewer replans | **3–8%** (≈1–3 min) | 0.5–2 s per LLM call/avoided failure |
| Async I/O only (no speculative overlap) | **~0–10%**, mostly responsiveness | little raw wall change |
| **Combined phased plan** | **~35–55% reduction** (≈3.5–5 min saved per 10 min) | 1.5–2× faster on verification/wait-heavy tasks; not 5–10× |

The biggest risk is trading correctness for speed: every verifier optimization
must preserve fail-closed acceptance, creation-provenance checks, strict positional/
literal checks, and stop/steer precedence.

## Independent survey agent — code-level findings and prioritized plan

Survey scope: re-derived 65 recent runs (2202.6 s wall) and inspected
`session.py`, `providers.py`, `verify.py`, `input_backends.py`, `frames.py`,
`settings.py`.

### Confirmed measured breakdown
- Verification: 123 attempts, **758.3 s (34.4%)**: Ollaya 342.7 s over 123 calls
  (11 timeouts at ~20 s; 13 calls >10 s = 260.9 s) + LLM fallback 417.6 s over
  118 calls (avg 3.54 s). Escalation occurred on **118/123 attempts (96%)**;
  ​`requires_strict_position_verification` marked **71/123 attempts strict**
  (52 rejected, 19 accepted), so most Ollaya calls are ineffective pre-checks.
- Explicit waits: 331 actions, **642.5 s (29.2%)** — 157 fast-path waits (342.0 s)
  and 174 planner waits (300.6 s).
- Provider planner: 82 calls, **361.7 s (16.4%)** avg 4.41 s, p90 7.57 s; median
  request payload ~89 KB, max 1.39 MB; >300 KB calls averaged 8.85 s vs ~4.0 s.
- 28 runs required >1 provider planning call. 17 verification attempts repeated
  with zero actions executed between attempts, costing 86 s in verifier calls.
- Action execution total ~187.7 s (8.5%); `_sync_provider_mode_hint` runs up to
  3 synchronous `xdotool`/`xprop` subprocesses before every plan, and wait pacing
  is steer-preemptible but not stop-preemptible.

### Async/concurrency verdict from survey
- Async alone cannot shorten the sequential critical path; raw speedup ~0–2%,
  only responsiveness/cancellation. Persistent HTTP keep-alive may save 1–4%
  pending connect/TLS measurement. Parallel speculative verification is an
  opt-in privacy/cost tradeoff, not the primary fix.
- Best wins are algorithmic: skip unused primary calls, bound primary budget and
  circuit-break timeouts, stop unchanged-screen retries, and replace fixed waits
  with bounded readiness/condition waits.

### Prioritized backlog
- **P0-1 (high confidence, low effort):** skip Ollaya primary entirely when
  fallback is configured and instruction is strict; call fallback directly,
  preserve fail-closed semantics and logs. Est. **150–200 s (7–9%)**.
- **P0-2:** per-attempt Ollaya budget (e.g. ~3–4 s override) + circuit breaker/
  cooldown after timeout/error; preserve 20 s fail-closed default for standalone
  Ollaya. Est. **60–110 s net (3–5%)**.
- **P0-3:** remove redundant post-`open_app` sleeps and replace fixed fast-path
  waits with bounded condition/readiness waits (window exists/focused, dialog
  gone, file exists, frame quiescence) with original seconds as ceiling.
  Est. **180–260 s (8–12%)**. *Partially implemented already: fixed fast-path
  wait budgets cut 4–17 s each and live-validated.*
- **P0-4:** fail-fast verification retries when no action executed and frame
  digest is unchanged since rejection (fail-closed, no repeat verifier call).
  Est. **50–85 s (2–4%)**.
- **P1:** adaptive verification settle (30–60 s), adaptive planner wait early
  exit opt-in (90–180 s, medium risk), HTTP keep-alive (20–80 s), opt-in
  parallel verification (40–80 s), payload/image compression (20–50 s).
- **P2:** Dexter connect timeout/circuit breaker/background warmup (10–40 s),
  cancelled plan request cleanup, cache hot-path subprocess window probes,
  lazy PNG encoding.
- **Phase 1 combined target:** ~380–580 s saved of 2202 s (**17–26%**);
  with validated Phase 2 **~25–35%** total wall reduction, target ~1.4–1.7×
  faster on verification/wait-heavy workflows without success-rate regression.
- **Do not** rewrite the loop wholesale to asyncio or parallelize desktop tasks;
  preserve single-threaded input atomicity, fail-closed verification, strict/
  positional/literal guards, steer/stop responsiveness, privacy/redaction, and
  frame-cache no-reference rules.

### Instrumentation to add for verification
- Verifier per-attempt: strict flag, primary skipped/reason, primary_ms/status,
  fallback_ms/status, escalation reason, frame digest prefix, budget/circuit.
- Session phase timing: settle_ms, frame_wait_ms, plan_ms, action_ms, verify_ms,
  wait_requested_s vs early-exit reason; result totals.
- HTTP phases: connect/TLS/headers/TTFB/body/response bytes/connection reused.
- Condition waits: requested/elapsed/early-exit reason and condition timeout rate.
- Read-only replay analyzer over event JSONL plus synthetic-clock unit tests and
  live X11/Xvfb e2e success-rate checks before/after each atomic change.

## Implemented optimizations and measured results (turn progress)

- **Verifier (`verify.py`, commits `478d09f`, `093e1eb`)**
  - Strict positional/literal/placeholder instructions skip the redundant local
    Ollaya call entirely and go straight to the required LLM verifier.
  - Non-strict primary runs in a daemon worker with hedged fallback after
    configurable `hedge_s` (default 1.0s; env `OPENSKYDIVE_VERIFY_HEDGE_S`).
  - Per-instance circuit breaker routes subsequent calls straight to fallback
    after a primary error/timeout (fail-closed preserved).
  - Ollaya default timeout reduced 20s → 8s with env overrides.
- **Session (`session.py`, commits `caa5578`, `b073633`, `016fb41`, `2ad1c4d`)**
  - One feedback retry is still allowed after a rejected verification.
  - If the retry again returns no actions, no action executed and the screen is
    unchanged (sampled pixel digest threshold), stop `unverified` before paying
    for another verifier call; no false completion path added.
- **Fast-path waits (`providers.py`, commits `d49af8e`, `593d790`)**
  - Impress 23.5s→6.75s, Writer 16.5s→7.85s, Calc 10s→4.1s, Nemo 9.6s→6.5s,
    Evince 8s→4.2s, Calculator 4s→2.1s, xed 16s→8.2s.
- **Real desktop validation**
  - Impress ODP saved exact title (`perf1-impress.odp`, 14,053 B) in **24s** vs
    earlier 31s real69 (action phase 9.5s; verifier LLM 14.0s).
  - Writer ODT saved exact text (`perf2-writer.odt`, 10,142 B) in **14s** vs
    earlier 25s real58 (**-44%**).
  - DuckDuckGo quoted search verified in **7s** vs earlier 10s (**-30%**).
  - Calculator non-strict D1 accepted `17.5×4=70` in **5s**.
  - No-progress `"I want you to"` stopped fail-closed in **18s** vs earlier
    114.8s (**-84%**) with clear no-progress unverified reason.
  - Direct fast-path action validation: Impress 9.17s, Writer 9.38s, Calc 5.0s,
    Calculator 3.0s, Evince 5.2s, Nemo 8.0s, xed 9.8s.
- **Regression verification**
  - Full headless suite: `Ran 1486 tests in 91.331s — OK (skipped=43)`.
  - `scripts/benchmark.py` ALL PASS: open-and-type 67ms, click-coords 42ms,
    circle-and-type 41ms, risky-denied 21ms; scored **6/6** PASS.

## Release and system installation

- Released **v0.3.1** with wheel (`908K`) and sdist (`1.4M`) assets:
  https://github.com/vipulgote1999/openskydive/releases/tag/v0.3.1
- Installed the downloaded GitHub release wheel into
  `/home/vipul/.local/share/openskydive/venv` (replaced 0.3.0):
  - `openskydive.__version__ == 0.3.1`
  - module path `/home/vipul/.local/share/openskydive/venv/lib/python3.13/site-packages/openskydive/__init__.py`
  - `uv pip check`: all 27 packages compatible.
- Verified installed launcher `/home/vipul/.local/bin/openskydive` on a live
  desktop task from outside the repo (`/tmp`): `Open Calculator, compute 21 * 2,
  confirm 42` completed in **8s** including wrapper/env overhead; active
  `Calculator`, screenshot shows `21×2 = 42`. This confirms the launcher and
  system installation now include the performance optimizations.

## Audit follow-up fixes (v0.3.3)

Addressing the independent root-cause audit (verification 40%, waits 39%,
cursor flight 4–24%, voice gate fail-open, GUI poller log churn):

- **Adaptive verification settle (`session.py`)**: `_fresh_verification_frame`
  now polls frames in 40ms chunks; navigation settle returns after a
  significantly changed frame plus short quiescence (~0.25s) instead of always
  sleeping 3.5s; small settle 0.35s stays as safe fallback when unchanged;
  stop/steer break immediately.
- **Condition-based waits (`actions.py`, `input_backends.py`, `providers.py`)**:
  wait actions accept validated declarative `until_window_title/gone`,
  `until_file_exists/gone`, `until_file_min_bytes` with `seconds` as max cap;
  fast paths use file/window readiness for Impress/Writer/xed/Evince/Nemo;
  planner prompts discourage unnecessary/long fixed waits and document
  readiness conditions. Live direct fast paths: Impress 9.17s→**6.53s**,
  Writer 9.38s→**6.76s**, Nemo 8.03s→**5.90s**, Evince 5.23s→**4.34s**.
  End-to-end Writer CLI task **10s** (was 25s originally, -60%).
- **Cursor flight + drag (`cursor_overlay.py`, `input_backends.py`)**: flight
  clamp 0.55–1.20s → **0.06–0.22s**; X11 drag settle sleeps cut from
  0.3/0.1/0.05/0.3 to 0.15/0.06/0.025/0.18 preserving motion steps and
  release safety. Live full 45-action Excalidraw fast path **13.73s**.
- **Voice gate (`decide.py`)**: decider HTTP error/malformed replies still fail
  open for clearly actionable commands, but clearly incomplete partials
  (`"I want you to"`, `"can you"`, `"open"`, `"please"`) now fail closed and
  are uncached, preventing wasted planning/verification cycles.
- **GUI poller/log churn (`webui.py`, `gui_voice.py`, `hex_stt.py`, `voice.py`,
  `netpolicy.py`)**: 2–5s TTL caches for voice/model/speech/settings status,
  invalidation on settings/listening changes; discovery/status/speech/URL
  validation logs deduplicated per state change/session, removing ~20
  events/sec idle log flood while keeping live state dynamic.
- **Tests**: full headless suite **1527 tests OK (skipped=43)**.

## Second improvement loop (v0.3.4)

Post-v0.3.3 breakdown still showed deterministic fast paths dominated by
remaining fixed sleeps (xed 6.7s of 8.19s; Calc 4.1s of 4.30s; Calculator
2.1s of 3.06s; Evince 3.32s of 4.38s), plus expensive readiness polling:
`list_windows()` via xdotool search + per-window getwindowname took ~63 ms,
so condition waits paid that on every poll. `open_app` also slept 500 ms
between new-window checks.

### Fixes

- **Fast X11 window enumeration (`input_backends.py`)**: `list_windows()` now
  uses one `wmctrl -l` call (~3 ms vs ~63 ms) with xdotool fallback.
- **Faster launch readiness polling (`input_backends.py`)**: template dialog,
  `_focus_new_window`, and `open_app` poll every 100 ms (10x finer) while
  preserving existing timeout budgets.
- **Exact app-window matching bug fix (`input_backends.py`)**: xdotool
  `--class` is a substring/regex match, so opening LibreOffice Calc with
  GNOME Calculator running focused Calculator via token `calc` and typed the
  formula into the wrong app. WM_CLASS candidates now require a whole class
  component match, and title fallback uses word boundaries.
- **Shortened deterministic fast paths (`providers.py`)**: short paint/focus
  settles after `open_app`, bounded `Save` / `Open Document` / `Excalidraw`
  window conditions, and file-exists save conditions. Excalidraw uses title
  readiness plus a 0.7 s canvas settle; browser search title conditions were
  intentionally not used because Chrome updates the title before results
  render (kept the safe 3 s wait).

### Live before/after (X11 ActionExecutor, repeated, outputs verified)

| Fast path | v0.3.3 | v0.3.4 | Change |
|---|---:|---:|---:|
| Writer ODT save | 6.83 s | **2.99 s** | -56% |
| Impress ODP save | 6.17 s | **3.50–3.63 s** | -43% |
| xed text save | 8.19 s | **2.90 s** | -65% |
| Nemo search+rename | 5.92 s | **2.90 s** | -51% |
| Evince PDF open | 4.38 s | **1.89 s** | -57% |
| Calc formula (cold) | 4.95 s | **1.62 s** | -67% |
| Calculator compute | 3.06 s | **1.29 s** | -58% |
| Excalidraw 45-action draw | 13.73 s | **8.65 s** | -37% |

Verified content: Writer/Impress ODT/ODP XML text, xed file text, Nemo rename,
Calc A1 shows 42 (screenshot), Calculator shows 42, Excalidraw clean-canvas
screenshot has all blocks/title/arrows. End-to-end verified CLI runs from the
modified source: Writer **7 s** (v0.3.3 audit run 10 s, original 25 s) verified
attempt 1; Calc **7 s** verified attempt 1.

Full headless suite: **1533 tests OK (skipped=43)**.
