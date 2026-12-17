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
