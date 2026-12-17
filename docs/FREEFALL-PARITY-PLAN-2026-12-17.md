# Freefall parity plan — 2026-12-17

Source surveys (read-only sub-agents, evidence kept under `/tmp/opencode/surveys/`):

- `ff-latest-repo.md` — `walidboulanouar/freefall` main at `4ddb9ab5ba` (2026-12-16), v0.2.0 release, 1,174 open PRs (+335 since 2026-12-16), no new feature branches (3 dependabot branches only).
- `ff-pr-deepdive.md` — 33 PR diffs inspected; 5,504-line raw evidence in `/tmp/opencode/ff-prs/`.
- `ff-binary-rea.md` — REA/Ghidra deep tools unavailable (JDK17/Ghidra env unset); static delta of latest Linux AppImage (same v0.2.0 hash) vs `main`: egress/provider allowlists + `keep_local`, acting lock, StreamGuard, early STT, routines, terminal typeahead discard, open-link TLD validation, Nemotron decider, expanded safety/redaction, frame-hold generation, empty-reply stop.
- `ff-web-features.md` — public sites/releases/PRs/search survey: MemoryStore/per-app notes, saved routines, draw/answer-card overlay, local STT catalog, Ed25519 updater, background mode PRs, external MCP tools (MCP intentionally out of scope).
- `ff-gap-plan.md` — code-level gap audit and P0/P1/P2 plan (baseline 1,293 tests OK at start of wave).

## Wave 1 (in progress via implementation sub-agents)

| Workstream | Files (exclusive) | Ported ideas / PRs | Tests |
|---|---|---|---|
| A. Provider hygiene + retryable fallback | `openskydive/providers.py`, `tests/test_providers.py` | #1044 untrusted context sanitizer; #1467/#809 retryable `ProviderError` taxonomy + fallback only on retryable pre-dispatch failures | `tests.test_providers` |
| B. Instant undo + repeated stop utterances + chord fix | `openskydive/instant.py`, `openskydive/voice.py`, `openskydive/cli.py`, matching tests | #270 conservative `undo`/`undo that`/`take that back` → Ctrl+Z; #1396 `press cmd+.` chord preservation; #1023 whole-utterance repeated stop phrases (stop/stop it/stop now/never mind) handled before planner | `tests.test_instant`, `test_voice`, `test_cli`, `test_cli_controls` |
| C. Redaction + replay hardening | `openskydive/redact.py`, `openskydive/replay.py`, tests | #1447 labelled secret/AWS/Cookie/token scrubbing; #1384 PEM block unpacking; #1554 regular-file-only replay reads (FIFO/device rejection) | `tests.test_redact`, `test_replay`, `test_logging` |

## Wave 2 (next, after Wave 1 merges)

- Safety correctness from REA delta: confirm close/quit/destructive shortcut combos, Return-in-focused-field confirmation, shell obfuscation normalization, typed-line accumulator, element-name floor.
- Voice parity: adaptive energy VAD/noise escape, early transcription during pause, pinned local multilingual STT catalog/cleanup (`[BLANK_AUDIO]`).
- Privacy/background: wire `privacy.py` target binding into CLI/session (`--private`), frame-hold dispatch (`frames_held`), capture change-gate + heartbeat + exclude-app, multi-display output selection; background targeted input mode + drive consent/fail-closed.
- Planner speed/correctness: line-streamed planner + StreamGuard, long-session compaction (#1173), routine sanitized replay, per-app notes/memory store.
- UI: tighten warm Freefall-inspired Flight Deck (remove remaining backdrop blobs, responsive short/mid viewports, truncation/contrast), Ollaya vision verifier model field in Settings.
- Verifier: document/calibrate Ollaya `d1:3b-vision` thresholds; optional hybrid fallback; never accept low-probability screens.

## Verification discipline

- Every landed change: small atomic explicit-path commits; full headless suite:
  `env -u DISPLAY -u WAYLAND_DISPLAY OPENSKYDIVE_NO_OPENCODE_AUTH=1 /home/vipul/.local/share/openskydive/venv/bin/python -m unittest discover -s tests -q`.
- Real-world testing only (no simulated/local test web apps): Chrome on real websites (YouTube search+play, Wikipedia article) and real filesystem/apps (Nemo Documents) with independent verification via active window title + screenshots + visible state; compare OpenSkydive's verified verdict against independent evidence and fix inconsistencies.
- Live results so far (2026-12-17):
  - Wikipedia "Alan Turing" article: OpenSkydive verified (`ollaya:d1:3b-vision` 0.82) — independent window title/screenshot matched.
  - YouTube lofi hip hop first video: OpenSkydive verified via D1 (completed=0.61) after autoplay fix — independent frames 2 s apart showed advancing playback and matched window title; 10 s run.
  - Nemo Documents: OpenSkydive verified after `open_app Files→nemo` mapping and noul-only verdict calibration — independent window title `Documents` matched.
  - Gmail compose draft: still failing (planner skipped prerequisite Compose click / mis-coordinates under LLM-only fallback; D1 verifier correctly rejected). Next fix: prerequisite-step prompt + real re-test; inspect without sending.
