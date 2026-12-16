# Freefall analysis and OpenSkydive comparison

Date: 2026-12-16. Factual reverse-engineering / architecture review of the open-source Freefall app and comparison
with the current OpenSkydive worktree.

## 1. Scope and method

- **Source review.** Freefall is MIT-licensed (`/tmp/opencode/freefall-analysis/LICENSE`, "MIT License, Copyright (c)
  2026 Freefall contributors"). The complete public repo was cloned read-only at `/tmp/opencode/freefall-analysis`;
  `git log -1` is `2c67a77efcbe2b9241bc88e3819b78595f016530` (2026-12-16, "Freefall 0.2.0: security hardening..."). It
  contains the Python brain (`src/freefall/`), Swift macOS app (`app/`), and Rust Linux/Windows preview clients
  (`clients/`).
- **Source review and separate binary analysis.** No Freefall code was executed; the architecture review read
  source, tests, docs, and packaging metadata. A separate static binary analysis of the Freefall v0.2.0 Linux
  client was performed with Ghidra MCP as an external reverse-engineering tool and is recorded in
  [`docs/GHIDRA-FREEFALL.md`](GHIDRA-FREEFALL.md); that is unrelated to OpenSkydive's own MCP server support,
  which is intentionally deferred/ignored here. OpenSkydive's fresh full headless suite was run for this document
  (**793 tests OK, skipped=42** on 2026-12-16); test-file references identify the coverage.
- **Clean-room / attribution.** Both projects are MIT. Freefall
  concepts were reimplemented independently; OpenSkydive's `openskydive/instant.py` docstring says "inspired by
  Freefall's instant.py, reimplemented for OpenSkydive's action model", and no Freefall code was copied verbatim. The
  user supplied `https://freefall.site/` (an independent comparison page, described as unaffiliated with the
  maintainers/OpenAI per its footer; not used as evidence for code behaviour) and
  `https://github.com/walidboulanouar/freefall`.

## 2. Freefall architecture map

Freefall is **macOS-first**: README says macOS 14+ Apple silicon (Intel not supported; `README.md` lines 21-25), with
Windows and Linux "preview" clients (Windows MSI unsigned, Linux AppImage; README lines 25, 479).

- **Python brain (`src/freefall/`).** `pyproject.toml` declares version 0.2.0, Python `>=3.11`, MIT, exact-pinned
  dependencies including `mcp`, `click`, `cryptography`, `httpx`, `websockets`, `pillow`, `mss`, `starlette`,
  `uvicorn`, and darwin-only `pyobjc` frameworks (lines 6-75). Optional extras add microphone `sounddevice` and
  on-device STT `onnx-asr`/`onnxruntime` (lines 77-97). Providers are "thin HTTP clients" with no vendor SDKs (README
  102).
- **Planner providers and deciders.** `vendor:model` chooses OpenAI Responses, Anthropic, Gemini, Gemini
  Computer Use/Live, OpenRouter, DeepSeek, Ollama/LM Studio/vLLM/OpenAI-compatible, ChatGPT via Codex CLI, or realtime
  models (README 330-345). `--decider` chooses OpenAI Decisions, structured output, TypeSafe Jev, Nemotron Decision,
  or offline `local` heuristics (README 345).
- **Brain server.** `freefall serve` runs planner, decision model,
  safety gate, and tasks behind a local WebSocket (`ws://127.0.0.1:8765/v1/session` default; README 114, 216-222).
  `server/session.py` owns frame ring, tasks, modes, audio buffer, confirmations, and client events (`Session`, lines
  218-330).
- **Safety gate.** `safety/gate.py` is a 1,210-line allow/confirm/deny gate (§3.6).
- **Capture.**
  ScreenCaptureKit in the app; `capture/gate.py` (67 lines) has pure-Pillow downscale/JPEG/thumbnail/change-gating
  helpers. README describes continuous change-gated, downscaled, timestamped screen frames, Retina and multi-display
  aware, `--exclude-app` (README 103).
- **Audio/STT.** `audio/` has `stt.py` (pluggable specs), `local_speech.py`
  (ONNX catalog), `voice.py` (partials/intent threshold/VAD), `vad.py` (energy VAD), `early.py` (early transcription
  in end-of-speech pause), `utterance.py` (silence/noise-tag/stop words), plus sources/voice helpers.
- **Live mode.**
  `live/` has `base.py` (`LiveBackend`/`LiveEvent`/`Usage`), `agent.py` (tool calls → command lines), `resolve.py` (AX
  tree then grounding model), and `gemini.py`/`openai.py`/`qwen.py`/`fake.py` backends (README 183-194).
- **MCP.**
  `mcp/__init__.py` exposes tools over stdio and optional local HTTP (§3.7).
- **Clients.** `app/` is the Swift macOS
  menu-bar app, headless `freefall-client`, and `FixtureApp`; `clients/` is a Rust workspace (`protocol`, `core`,
  `windows`, `linux`, brain pieces). Linux crate uses pinned `x11rb`, `zbus` AT-SPI, `jpeg-encoder`, optional
  `pipewire` (`clients/linux/Cargo.toml`, `clients/README.md`).
- **Telemetry.** Local-only owner-readable JSONL under
  `runs/` plus replay reader; frames are not stored, typed text is stored (so runs are private) (`telemetry.py` 1-6,
  31-36; README 458). No off-machine telemetry.

## 3. Key mechanisms worth learning

### 3.1 Instant command grammar and conservative task guards
`src/freefall/instant.py` (420 lines) matches a small English grammar **before any model call** and returns ordinary
command lines. Docstring lists `open`, `scroll`, pages, next/previous tab, zoom, browser shortcuts (`find`, `open the
find bar`, back/forward/reload/new tab/undo, plus Spanish phrasing), `press`, click variants, `type`, `again`/`a
little more`, and `another page` (lines 1-26).

Guards: tasky connectors (`_TASKY`: and/then/in/to/with/for/… or punctuation) and article prefixes (`_ARTICLE`) return
`None` (lines 50-58, 204-206); polite prefixes/suffixes are stripped (55-58, 208-210). Quoted `type` is always
literal; unquoted `type` rejects tasks/articles, multiline, non-printable, or overlong text (`MAX_TYPE_CHARS`, lines
240-252). `open` accepts only short safe names and routes links/mailto through `open_links.instant_link` (211-216,
254-268). Scroll constants: 120 px/notch (3 lines of 40 px), default 3, max 30; page is 85% of frame height, max 10
pages (41-47, 270-304, 365-369). `again`/`a little more`/`another page` use a **15-second repeat window**
(`REPEAT_WINDOW_S`, 41; half scale for "little more", 336-341, 370-371). `find/back/forward/reload/new_tab` match only
when target/frontmost app is a known browser (`BROWSER_ONLY`, `is_browser`, 94-141, 230-238); `undo` is global. macOS
uses cmd, others control (`_shortcut_keys` 144-151; zoom 311-314). `plan()` uses pointer coordinates if known (scrolls
at frame centre; click requires pointer; lines 351-391); `pointer_in_frame` maps global points via cropped region
metadata or display origin/size (394-420). Matching is just the entry: `server/session.py` calls it in `start()`
(969-981), then `start_instant` and `run_instant` send generated lines through the **same safety gate, mode checks,
and client acknowledgements** with a `NoModel` planner stand-in (1127-1175), recording `instant=intent.kind` telemetry
(1134).

### 3.2 Four control modes and refusal/confirmation
Freefall `MODES = {"dry-run", "background", "drive", "guide"}` (`session.py` 47); client modes are intersected and
`dry-run` always added (401-413). App default is **background**, CLI default is dry-run unless `--live`, Drive needs
explicit app consent (`ClientSession.swift` 1-17; `session.py` `drive_consent` 1223-1229). README table (253-258):

| Mode | Behaviour | Pointer | User input |
|---|---|---|---|
| Dry-run | Plans, shows companion at target, posts nothing | untouched | command stops |
| Background | Accessibility press/focus/insert or app-targeted input; another app may stay in front | never moves | ignored; keep working |
| Drive | Real mouse/keyboard; opt-in "Allow Drive mode" | moves | user takes over; command stops, held keys/buttons released |
| Guide | Explains, points, draws; never clicks/types; acting commands refused | never moves | ignored |

`BrainConfig` carries `guide`, `background`, `private_drive`, `dry_run` (`brain/loop.py` 124-181). `refuses()` refuses
every non-`GUIDE_VERBS` line in Guide, and global shortcuts plus rest of turn in Background (mouse release exempt;
591-606). `_refuse()` cancels assessment, marks `verdict=deny`, and adds explanatory model feedback (612-665).
`Session.brain()` wires mode flags (842-895). Prompts: separate `GUIDE_PROMPT` (prompt.py 167-194), per-turn
`BACKGROUND_HINT` (138-145), dry-run context saying commands are recorded not executed (363-375). All modes have **Esc
twice within 1 s**; Linux clients require a stop monitor for acting modes (`clients/linux/src/lib.rs`
`require_monitor`). Confirmations show a countdown pill with Cancel/Now (`README.md` 262-266; `BuddyModel.swift`
`Confirm` 58-68). Dry-run reports confirm verdicts as "would ask" and continues (`gate.py` 49-50). Moving/typing
interrupts planning in Drive and Dry-run (README 260).

### 3.3 Line-by-line streaming planner and StreamGuard
Prompt says each line runs as it is written, max 6 commands per turn (`prompt.py` 45-77; `commands.py` 95). In
`brain/loop.py` (~1670-1830), provider stream feeds `LineParser`; each completed command creates `ActionTiming`,
starts concurrent `gate.assess`, and queues `(cmd, timing, assessment, plan)` to a dispatcher that executes after
assessment; a `done` line suppresses later lines (`done_queued`). Risk checks overlap streaming (README 373).

`brain/stream_guard.py` (130 lines) guarantees each streamed line runs once: provider `Delta`s carry text, offset, and
attempt number. Same-offset/text chunks are dropped; chunks ahead of a gap wait in `_pending` (max 256); a new attempt
passes only beyond already-run text if it agrees, else `diverged` stops the turn so the planner re-sees the screen
instead of mixing two plans (docstring 1-18, `feed`/`_emit`). Plain `str` deltas pass unchanged because a model may
intentionally repeat a line (15-17). Loop turns divergence/unfilled gap into feedback (`loop.py` 1761-1805).

### 3.4 Fast typed decision model and offline heuristic fallback
`decide/base.py` defines `Question` (`kind` predicate/choice/score with options/levels), `Answer`
(probability/choice/probabilities/score/latency/ backend/confidence), and `Decider` protocol. Five questions live in
one place: `addressed_to_agent`, `target`, `step_done`, `risk` (5-level; high only for
send/delete/purchase/credentials), `needs_replan` (43-140). Backends expose `create(spec_rest, config)` (1-12).
`MalformedDecision` fails closed: malformed or out-of-range answers make the safety gate ask, not treat as no risk
(35-40).

`decide/local.py` is the offline conservative fallback when no decider key is set and inside the gate on decider
failure (1-5). It normalizes NFKC/casefold/ invisible chars, strips combining marks, checks Cyrillic/Greek lookalikes,
and has multiline risk word lists (Spanish/French/German/Portuguese/Russian/Arabic/ Hindi/Chinese/Japanese/Korean;
25-109, 163-225). `LocalDecider` answers predicates (addressed 0.85 if imperative else 0.3; needs_replan 0.1; else
0.5), picks choice by word overlap, and returns risk level (227-259).

### 3.5 Six-clock per-action telemetry
`clock.py` defines monotonic `SessionClock` and `ActionTiming`. Six clocks in ms (docstring 1-17; `clocks()` 67-78):
**observation** (frame captured → request sent, includes encode), **transport** (sent → headers), **inference**
(headers → first token of line), **dispatch** (line complete → OS event posted/mapped, includes safety gate/risk),
**app_response** (posted → first changed frame), **feedback** (changed frame → next planner request including it).
Also `line` (line start → newline) and `total` (frame_t → dispatched_t), with compact `format()` table (80-101).
`telemetry.py` writes one local owner-only JSONL (`0o700` dir, `0o600` file) per session under `runs/`, `t` in session
seconds (22-43); docstring notes typed text is stored, frames are not (1-6). Tasks/ instant events are logged
(`session.py` 995, 1134); `freefall replay` prints timing tables (README 154).

### 3.6 Safety gate, secrets, passwords, confirmations
`safety/gate.py` (1,210 lines) documents its order (docstring 1-52):
1. **Hard deny:** dangerous shell text (curl/wget
piped to shells/interpreters, command substitution, ANSI-C escapes, backslash continuations, Windows shell rules),
typed agent with checks off. `normalize_for_deny` undoes shell obfuscation for the check only (417-453, 366-380);
`text_rules` checks raw, normalized, and continuation-joined forms (789-830).
2. **Always-confirm combos:**
delete/close-quit/send/system shortcuts and typed text with a line break (presses Return mid-text; `CONFIRM_COMBOS`,
`SEND_COMBOS`, `CLOSE_COMBOS`, `rule_check` ~830-890). Close/quit still asks with confirmations off (docstring 40-46;
1113-1118).
3. **Decider risk score** with timeout, offline `LocalDecider` on remote failure; malformed/unusable
answers ask (docstring 11-17, 33-40; `risk()` ~973-1039).
4. **Element-name floor:** risky target element/dialog text
("Delete", "Send", "Submit", "Pay") asks even on low score unless it backs out (`BACKS_OUT`, e.g. Cancel) (18-24,
~918-970). Brain passes the table element under pixel click, drop/pointer hold-release, and focused element for
Space/Return.
5. **Fast path:** `press #N`/plain `type #N` on ordinary named AX text/search fields skip the risk
decider; pixel input, held keys, multiline/control text, text areas, combo boxes, password fields, unnamed elements,
dialogs, and sensitive names never qualify (`fast_name_ok` fails closed; 25-39, 580-700, 960-972). If AX focus fails,
client refuses `ax_focus_failed` rather than clicking at the element.

Password/secret protections: multilingual `SENSITIVE_FIELD` covers password/
login/user/card/OTP/identity/payment/recovery stems (580-667); README says "Password and secure field values are never
read or sent" (457), Private mode masks outside target windows (189, 434-438). Client can report `frames_held` when it
cannot hide a secure field or lacks Accessibility; session waits rather than planning from stale frames (`session.py`
~287-292, 1005-1015; README 245); Linux client also never reads password text (`clients/README.md`). App keys live in
login Keychain, passed only to the brain process it starts; provider errors echoing keys are scrubbed (README 216,
467). MCP HTTP requires a bearer token (459). `TypedLine` accumulates text typed since last Return across tasks/gates
so typed-in-pieces agent commands are re-checked whole at Return (`gate.py` 510-535, 789-830; `session.py` ~257-262).
With confirmations off, only close/ quit still asks; deny rules always apply (gate 40-46, 1113-1118; session 428-433).
Dry-run reports confirm as "would ask" and does not execute.

### 3.7 MCP server tools
`mcp/__init__.py` serves MCP over stdio by default and optional Streamable HTTP only on `127.0.0.1` with
`FREEFALL_MCP_TOKEN` (≥32 printable ASCII, no spaces) checked by constant-time HMAC (`LocalHTTP`, `run()` ~22-49,
~150-230). `Bridge` talks to a running brain over loopback control port (Unix socket; Windows named- pipe endpoint
file `{port, token}`), falling back to a local `Session(load_config())` (51-103). Tools: `freefall_observe` (latest
JPEG, sequence, mode, label, tasks), `freefall_run_task`, `freefall_task_status`, `freefall_tasks`, `freefall_act`
(command lines through same safety gate), `freefall_point` (optional Dexter lane), `freefall_decide` (typed questions
on current frame), `freefall_stop`, `freefall_set_mode` (README 291-328; mcp file 110-180). README warns token holders
see screen images and should be trusted clients (459).

### 3.8 Voice: partials, early action, local STT, push-to-talk, VAD
`audio/voice.py` pipeline: audio chunks → VAD → partial + final STT → `addressed_to_agent` decision → callbacks.
During speech it transcribes audio so far every `partial_every_s` (1.0 s); a partial with ≥4 words judged addressed
with p ≥ `act_threshold` (0.7) fires `on_intent(partial)` so the brain can start, and `on_final` delivers the final
transcript later for correction (1-11, 73-110, 117-200). Partials batch `intent_complete` with addressed and use the
smaller probability (91-107). Decider failure fails closed (no start unless judged addressed); final is `final` at p ≥
0.5 (217-244). `audio/early.py` starts STT during end-of-speech pause before push-to-talk release/hangover; if speaker
resumes, early result is discarded and full audio transcribed; `stt_early="auto"` only for local STT (1-29).
`audio/vad.py` is pure-Python energy VAD with adaptive noise floor, 90 ms start, 500 ms hangover, steady-noise escape
(750 ms, 10 dB below loudest, within 6 dB steady), 20 s max (1-67). Push-to-talk is hold ⌃Space (⌃⇧Space on
multi-layout Macs), pointer at release; `--stt-language` ISO code goes to STT and planner (README 224-234).
`utterance.py` skips silence before transcribing/cloud sending, strips noise tags (`[BLANK_AUDIO]`, `(coughing)`), and
treats whole-utterance stop words multilingually as stop (1-16). `whisper-local` uses literal loopback only, refuses
redirects/proxies, no key, and Live is refused while enabled (README 157-173; `stt.py`). On-device models
`parakeet:v3`, `canary:180m-flash`, `whisper:small`, `whisper:turbo` use ONNX Runtime/`onnx-asr`, downloaded from
pinned HF revisions with SHA-256 via `freefall speech-model install` (README 353-362; `local_speech.py` 1-20,
catalog); DMG ships ONNX runtime for Python 3.12/3.13, source adds `[local-stt]` (pyproject 80-97). Spoken replies are
off by default; on-device `AVSpeechSynthesizer` needs no key/network, optional OpenAI cloud voice streams PCM and
falls back without key (`Speech.swift` 1-60).

### 3.9 Live mode realtime providers
One persistent realtime multimodal session: mic audio and changed frames stream in, model hears/sees and calls tools
while user talks (README 183-194; `live/base.py` 1-10). `LiveBackend` defines `connect`, `send_audio`, `send_frame`,
`send_text`, `send_tool_result`; `LiveEvent` kinds include transcript/audio/tool/ interrupt/usage (`base.py` 60-110).
Providers `gemini-live` (default), `openai-realtime`, experimental untested `qwen`, offline `fake:fixture` (README
190). `live/agent.py` tools `act`, `find`, `check`, `say`, `draw`, `task` (56-113, handlers 481-489; task
delegates/adds/status/stops planner). Prompt tells model to use described targets (`@"target"`/find refs), never raw
coordinates; `resolve.py` resolves from accessibility first then grounding model (1-14; README 187). Raw coords
accepted only near something `find` returned (README 188). Actions use same safety gate/modes/Esc-twice; Private mode
captures one app and masks outside it; password values never read (188-189). Live refused when local STT enabled
because it streams audio (`session.py` 1250-1258). README labels Live preview, real-model results still being
measured, OpenAI Realtime not run against live API (194).

### 3.10 Capture change gate, multi-display, privacy
`capture/gate.py`: `fit_size` caps long edge without upscaling, `downscale` bilinear, `encode_jpeg` quality 70,
`thumbnail` gray 96×60, `diff_score` mean absolute diff of thumbnails. `ChangeGate` keeps a frame when score ≥
threshold (default 1.5) **or** heartbeat_s elapsed (default 2.0 s) so model never works from stale view (9-67). README
says ScreenCaptureKit only sends changed frames, downscaled/timestamped, Retina and multi-display aware,
`--exclude-app` hides an app from capture (103). Frames carry display metadata; session stores displays origin/size
(`session.py` ~338-341, 411-418) and instant pointer mapping uses it. Default capture is whole screen; **Private
mode** captures only one app's windows with rest masked/cropped, binds input/focus to that app, never falls back to
whole display (README 245, 434-438; `clients/README.md`). Optional `frame_guard` drops frames before ring and can stop
Live/tasks when tripped (`session.py` ~500-530). No telemetry off-machine (README 458).

### 3.11 Companion states/UI, onboarding, disclosure
`app/.../UI/Theme.swift` defines `BuddyState` cases `idle, listening, thinking, working, waiting, paused, error, done`
and maps protocol labels (120-150). `BuddyModel` owns pose/trail/shake/breath/ripple, type-on bubbles, countdown
confirm paused on hover, ink clipped to target windows, and cancels pending confirmation if leaving waiting
(`BuddyModel.swift` 1-150). `Flight.swift` plans a quadratic-Bezier "Drop" flight arcing upward to target with cubic
easing, trail/tilt/scale. `Overlay.swift` creates click-through nonactivating panels at screen-saver level,
`sharingType = .none`, drawing ink/trail/bubble/pill with only the pill clickable (4-100, 114-140). Onboarding asks
Screen Recording, Accessibility, Microphone, Input Monitoring (if needed), model choice/key into login Keychain,
states plainly what is sent to whom, then runs a **dry run** on real screen; a keyless Demo model is offered (README
54, 236-245). Disclosure requires acceptance before any frame is sent, persists consent per recipient, and shows
menu-bar destination ("Screen → OpenAI"; `AppState.swift` 196-214, 424-546, 597-601; README 432, 430-447);
`Disclosure.swift` builds first-run text/recipients and docs site has a privacy page. Downloads are not Apple-signed
yet; installer verifies SHA-256 before clearing quarantine (README 47-52).

### 3.12 Docs, site, and benchmark approach
`docs/` is a static public site: `index.html`, comparison/FAQ pages (`freefall-vs-openai-skydive/`,
`freefall-vs-opensky/`, `best-openai-skydive-alternatives/`, `openai-skydive-alternative-*`),
`what-leaves-your-computer/`, `install.sh`, `llms.txt`, `style.css`, sitemap/robots. Pages are dated ("15 Dec 2026");
footer of `docs/index.html` says MIT and "Not affiliated with OpenAI." `BENCHMARKS.md` runs **offline with no model,
no network, no real input** (lines 1-24), using stand-ins for STT/ model/safety decider and a simulated app over real
wire/session/loop/gate. Scenarios: `search`, `answer`, `scroll`, `find`, `click`. Tables report p50/p95 for
**endpoint, feedback, pointer, action, answer, done**, plus planner calls, frames-to-model, success; raw runs live in
`benchmarks/`, rendered by `scripts/bench_report.py`; each table records command/seed/run count/machine/ date (1-120).
README cites offline `make bench-speed` rendered from committed runs (375); a screenshot comparison note is "single
run, not a benchmark" (372).

## 4. Freefall vs OpenSkydive feature matrix

Status: **implemented** = in OpenSkydive source; **partial** = present with limits; **not yet** = absent in current
tree; **n/a** = macOS-specific.

| Area | Freefall | OpenSkydive |
|---|---|---|
| Platform | macOS 14+ native; Windows/Linux preview | Linux-first: X11, Wayland (grim/portal/wtype/ydotool/wlvirtual), synthetic |
| License/runtime | MIT; Python brain + Swift app + Rust clients; many pinned deps | MIT; Python ≥3.10 stdlib-only runtime, optional extra deps |
| Capture | Continuous ScreenCaptureKit, change-gated/downscaled/timestamped, Retina/multi-display, exclude app | Producer latest-only 5/15 fps; X11 XGetImage/scrot, Wayland grim/portal; single output selection; no change gate/heartbeat or multi-display config |
| Model-facing stream | Continuous feedback + line-by-line planner | Per-step latest/recent frame(s); `plan_stream` sends sequence with timestamps (`stream_frames` 8); not token-level live video while acting (SPEC F1) |
| Providers | OpenAI, Anthropic, Gemini (+Live/Computer Use), OpenRouter, DeepSeek, local/self-hosted, ChatGPT via Codex, realtime | Mock, OpenAI-compatible HTTP, Dexter-1, d1-Omni-2B, hybrid, planned-hybrid, fallback, experimental realtime-audio |
| Instant commands | Full grammar: scroll/page, tabs, zoom, browser shortcuts w/ browser check, press/click/type, open app/folder/URL/mailto, repeat 15 s, Spanish | **Implemented subset** Linux: scroll/page (7 notches/page), tab/zoom, press, click/double/right (needs pointer in frame), guarded type, open app, repeat 15 s/half; parser hardening from PRs #1101/#719/#1170/#1161/#642/#280 (curly quotes, NFC, any-whitespace verbs, literal `+`/punctuation/Backspace, right-modifier aliases); same guard/modes (`instant.py`; test_instant.py) |
| Control modes | dry-run, background (app default, pointer untouched), drive (consent), guide; Esc twice | drive (default), dry-run, guide; no background; guide refuses acting; dry-run records `wouldExecute`; per-mode provider prompt hints; web UI mode switch. No app consent gate; tests/test_modes.py |
| Streaming line parser | Streams lines as written; StreamGuard dedupe/reorder/retry, divergence stop | **Not yet**: list plans, one action per step by default (whole chunk optional); no token/line parser or StreamGuard |
| Typed decision model | Predicate/choice/score deciders (Decisions/structured/Jev/Nemotron/local) for addressed/done/risk/replan | **Partial/implemented optional layer**: `openskydive/decide.py` Question/Answer/LocalDecider/OpenAICompatibleDecider/OllayaDecider with `risk`/`target`/`step_done`/`needs_replan`/`addressed_to_agent`/`intent_complete` builders; multilingual risk hardening (#981/#629/#695), `MalformedDecisionError` (#1062), Claude temperature omission (#872). CLI `--decider off\|local\|openai-compatible[:model]\|ollaya[:model]` gates `--voice-stream` addressing/intent in one call (both p ≥ 0.5, per-stream cache, fail-open redacted warnings, #1181) — not the main planner/safety. Ollaya typed backend tested via fake transport/unit; live `POST /api/decide` unverified pending model download (see docs/OLLAYA.md) |
| Completion verification | Planner done claims checked before completion (`verify_done`/`step_done` loop) | **Implemented optional** (`openskydive/verify.py`, default off): CLI `--verify off\|heuristic\|local\|openai-compatible[:model]` (env `OPENSKYDIVE_VERIFIER`) and `--max-re-verifications N` (default 2; 0 = one attempt). Heuristic offline verifier over events/history; OpenAI-compatible strict-JSON screenshot verifier. Session retries rejected claims with verifier feedback, stores `verified`/`verification_reason`/`verification`, emits `verify`/`verify-error`/`unverified`, stops `stopped_by=unverified`; Stop/steer precedence, dry-run previews never evidence, errors redacted, screenshot only sent when a screenshot verifier is configured. Tests: test_verify.py, test_verify_session.py, test_cli_controls.py |
| Six clocks | Per-action observation/transport/inference/dispatch/app_response/feedback in local JSONL | **Partial**: opt-in `--events-json` text/args/timing records; benchmark latencies; no six-clock per-action schema (has `replay_events.py` replay with line-numbered validation/instant coverage) |
| Safety guard | Deny obfuscation, confirm combos, decider risk+offline floor, element/dialog floor, safe-field fast path, typed-line tracking, dry-run would-ask, close exceptions | **Partial**: blocked patterns for destructive shell/credentials, remote scripts via separators/substitution, forced recursive `rm` spellings, backslash-newline continuations (#1040/#430/#417/#1041); risky `delete_file`/`send_message`; typed shell/cmdsub/credential/URL-transfer/modified-delete risky; deny by default/interactive prompt/`--auto-confirm-risky`; risk 0-100 + naive-Bayes `ml_risk`; web GUI approval card (SSE confirm, 30 s auto-deny, Stop permanently denies pending and rejects late/concurrent confirms race-tested, accessible `alertdialog`). Still no SafetyGuard decider risk/floor/fast path, typed-line recheck, or CLI/Tk countdown pill |
| Password/secrets | Never read secure fields; Private masking; `frames_held` wait; Keychain keys; error scrub; MCP bearer token | **Partial**: no-retention frames/audio default, transient WAV/temp files deleted; credential patterns; env-var API keys; provider/decider/verifier/STT error messages redacted via `openskydive/redact.py` (keys/tokens/URL credentials); bounded content-digest-keyed image caches with no Frame references, cleared by `clear_caches()`/`close()` and task end. Still no secure-field masking/frame-hold or keychain |
| MCP server | Implemented stdio + optional localhost HTTP bearer-token tools observe/run_task/tasks/act/point/decide/stop/set_mode | **Intentionally deferred/ignored** in OpenSkydive (not pursued). Ghidra MCP was used only as an external reverse-engineering tool for [`docs/GHIDRA-FREEFALL.md`](GHIDRA-FREEFALL.md), not as an OpenSkydive feature. |
| Voice input | Push-to-talk, VAD (adaptive/noise escape), decider-judged partial intent early action, early transcription, multilingual stop words, loopback whisper-local/on-device ONNX models | **Partial**: explicit `OPENSKYDIVE_STT_CMD` or optional local **Hex** Parakeet Unified English via `hex_stt.py` auto-discovery (external model not bundled; temp WAV deleted on completion/failure/timeout; bounded busy retry; see docs/LOCAL-STT.md); GUI `OPENSKYDIVE_GUI_STT=hex\|whisper\|auto` fallback to faster-whisper; streaming partials with dual-predicate decider (`addressed_to_agent`+`intent_complete`, per-stream cache/fail-open) and verb+object early step (`--voice-stream`), persistent listening/push-to-talk (X11), chunk RMS indicator. Still no bundled VAD, early-transcription/model-judged partial intent, or pinned model catalog |
| Spoken replies | Off by default; on-device AVSpeech, optional cloud voice | `speak` + `--announce`; local espeak/spd-say/flite when present, else text events |
| Live realtime | Preview: Gemini Live/OpenAI Realtime/Qwen; tools act/find/check/say/draw/task; AX→grounding resolver; same safety/modes; Private masking | **Not yet** always-on tool-calling live session; experimental `RealtimeAudioProvider` (fake-transport proven, real endpoint unverified) and d1-Omni segmented native audio (`--voice-audio-stream`) |
| Privacy/Private mode | Whole screen vs one-app Private mode, masking/cropping/app binding, fail closed, frame_guard, exclude app | **Partial**: no retention default, opt-in `--retain-frames`; Wayland portal consent; no app-isolated capture/masking on X11; single display selection |
| Companion/UI | Swift menu-bar app: 8-state companion, Bezier flight/trails, window-clipped ink, bubbles, confirm pill, settings/onboarding | Tk overlay + hosted Tk panel (`--gui-backend tk`) and **new local web Flight Deck** (React 19/TS/Vite, SSE, Presence Orb, Flight Log, mode switch, speed, stop, composer, risky-action approval card, animations, generated cutout assets); no native OS companion/flight animation |
| Onboarding/disclosure | Permission walkthrough, model/key setup, Demo, dry run, recipient disclosure + persisted consent, menu-bar destination | **Not yet** first-run onboarding/disclosure screen or recipient consent store; CLI prints provider/backend notices |
| Notes/tasks/routines/memory | Per-app notes (10 apps × 5, scoped to target/front, never disable confirmations), task store, routines, history/memory | **Partial/not yet**: in-memory conversation/action history + steering; no per-app notes, task UI, routines record/replay, or persisted memory |
| Update signing | macOS app/Windows MSI unsigned (Keychain/installer SHA-256) | Source/stdlib; no updater/signing pipeline observed |
| Docs/benchmarks | README, offline no-model benchmark page from raw runs, comparison/privacy site, llms.txt | README, SPEC F1-F17/E-ledger, BENCHMARKS recorded local/live runs incl. failures plus speed/STT/verification/Ollaya status, ROADMAP, UPSTREAM, FREEFALL-ANALYSIS/OPEN-PRS/GHIDRA-FREEFALL/LOCAL-STT/SPEED-OPTIMIZATION/OLLAYA docs, scripts/benchmark.py (tasks/scored/reaction/live), replay_events; no public comparison site |

## 5. What OpenSkydive incorporated in this change

These are present in the current worktree as part of this change. A fresh full headless suite run for this document
verified **793 tests OK (skipped=42)** on 2026-12-16 (`env -u DISPLAY -u WAYLAND_DISPLAY .../python -m unittest
discover -s tests -q`).

- **Instant commands (`openskydive/instant.py`, new; integration in `openskydive/session.py`).** Clean-room
  reimplementation of Freefall's conservative grammar for OpenSkydive's `Action` model: scroll/pages, tab/zoom
  shortcuts, press chords, click/double/right at current pointer, quoted/guarded type, open app, 15-second `again`/`a
  little more`; tasky/article/multiline guards return None. `AgentSession` tries it at `steps == 0` when
  `SessionConfig.instant_commands` is true, records an `instant` event, updates `_last_scroll`, skips the provider
  call, and still runs the safety guard and mode handling (Guide refusal, dry-run `wouldExecute`); a matched instant
  command ends `planner-done` without a model call. Parser hardening also covers Freefall PRs
  #1101/#719/#1170/#1161/#642/#280 (curly quotes, NFC normalization, any-whitespace verbs, literal `+`/named
  punctuation/Backspace, right-modifier aliases); covered by `tests/test_instant.py` and `tests/test_input_backends.py`.
- **Control modes `drive` / `dry-run` / `guide` and prompt hints.** `SessionConfig.mode` (default `drive`) is
  validated; `AgentSession.set_mode` switches while idle; dry-run previews actions, records
  `SessionResult.would_execute` and emits `dry-run` events with no desktop input while still allowing
  annotate/overlay/speak; Guide refuses acting commands with `guide-refused` and allows annotations/speech. Exposed
  via `--mode` in `cli.py`, `POST /api/mode` in `webui.py`, and the web UI mode switch.
  `AgentSession._sync_provider_mode_hint` injects `mode_hint` into prompt-based providers (`openai-compatible`
  includes it via `_mode_part`): Guide says never act/only explain-annotate-speak; dry-run says produce the real plan for preview;
  Drive is empty. In `providers.py`, `_SYSTEM` (per-step loop) and `_PLAN_SYSTEM` (complete-plan task) also include
  Linux shortcut guidance: prefer `ctrl+...` shortcuts, use dialog mnemonics (Alt+S Save) or Tab/Space, avoid
  clicking menu bars when an accelerator exists, avoid system-wide destructive shortcuts, and never request
  passwords/credentials. Covered by `tests/test_modes.py`, `tests/test_instant.py`, `tests/test_cli_controls.py`.
- **Optional fast decision layer (`openskydive/decide.py`, new; `openskydive/ollaya.py`, new).**
  `Question`/`Answer` (predicate/choice/score), offline conservative `LocalDecider`, structured
  `OpenAICompatibleDecider` (`OPENAI_API_KEY`/`OPENAI_BASE_URL`/`OPENAI_MODEL`, optional model override),
  and `OllayaDecider` for the local typed Ollaya HTTP daemon (see `docs/OLLAYA.md`); `resolve_decider(spec)`
  accepts `off|local|openai-compatible[:model]|ollaya[:model]`. CLI `--decider ...` (or `OPENSKYDIVE_DECIDER`)
  stores the decider in `SessionConfig.decider`; `_addressed_to_agent()` in `cli.py` asks both
  `addressed_to_agent` and `intent_complete` in one call for `--voice-stream` partial/final transcripts, requires
  both valid probabilities ≥ 0.5, caches successful verdicts per stream (failures never cached), and fails open with
  redacted warnings on decider/malformed errors (#1181). Local risk heuristics gained 7 languages, format-character/
  accent handling, and underscore/hyphen-joined matching (#981/#629/#695); `MalformedDecisionError` distinguishes
  malformed replies (#1062) and Claude/Anthropic models omit `temperature` (#872). Still gates only voice addressing/
  intent, not the main planner/safety. Live Ollaya status is honest: daemon active, model not installed and download
  blocked by network failure, live `/api/decide` unverified. Tests: `tests/test_decide.py`,
  `tests/test_voice_decider.py`, `tests/test_ollaya.py`, `tests/test_cli_controls.py`.
- **Completion verification (`openskydive/verify.py`, new).** Optional synchronous `HeuristicVerifier` (offline
  event/history checks only) and strict-JSON screenshot `OpenAICompatibleVerifier`; CLI `--verify
  off|heuristic|local|openai-compatible[:model]` (env `OPENSKYDIVE_VERIFIER`, default off) and
  `--max-re-verifications N` (default 2; 0 = one attempt). `AgentSession` verifies completion claims before
  accepting them, retries rejected claims with verifier feedback, records
  `SessionResult.verified`/`verification_reason`/`verification`, emits `verify`/`verify-error`/`unverified`, and
  stops `stopped_by=unverified`; Stop/steer precedence is preserved, dry-run previews are never evidence, verifier
  errors are redacted, and a screenshot is only sent when a screenshot verifier is configured. Tests:
  `tests/test_verify.py`, `tests/test_verify_session.py`, `tests/test_cli_controls.py`.
- **Speed optimization pass.** Tuned executor pacing, early frame-producer wakeup, adaptive
  `post_action_settle_s` (`SessionConfig`-only), static-frame stream dedupe, bounded content-digest-keyed provider
  image caches, and Dexter leased connection/session reuse. Full synthetic/mock/fake-transport measurements and
  tradeoffs are in `docs/SPEED-OPTIMIZATION.md` (low local numbers only, not live-model/OSWorld claims).
- **Local Hex STT integration (`openskydive/hex_stt.py`, new; `scripts/hex_stt.py`).** External local Hex CLI
  (`hex transcribe --json`, Parakeet Unified English) auto-selected for CLI/overlay mic input when
  `OPENSKYDIVE_STT_CMD` is unset and a recorder exists, and for GUI listening
  via `OPENSKYDIVE_GUI_STT=hex|whisper|auto` with faster-whisper fallback.
  Temp WAVs deleted on completion/failure/timeout, bounded busy retries,
  redacted/bounded errors, models external/not bundled. See `docs/LOCAL-STT.md`; tests `tests/test_hex_stt.py`,
  `tests/test_gui_voice.py`, `tests/test_overlay_voice.py`.
- **Safety, replay, and provider hardening.** Shell deny rules now cover remote-script separators/substitutions and
  forced recursive `rm`/continuation variants (#1040/#430/#417/#1041); replay validation emits line-numbered
  path/type/non-finite errors, handles missing/inaccessible/directory paths, preserves truncated-tail behavior, and
  covers sequential instant replay (#218/#493/#764). Providers expose leased/thread-safe content-keyed caches,
  `clear_caches()`/`close()`, and reject writes after close.
- **Secret redaction (`openskydive/redact.py`, new).** `redact()` scrubs configured API keys/tokens (including
  `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`,
  `OPENSKYDIVE_DEXTER_KEY`, secret-suffix env vars/registered vars), Authorization headers, URL credentials, query
  tokens/signed URLs, and key-shaped tokens before display/logging. Integrated into provider error paths in
  `openskydive/providers.py` (OpenAI-compatible HTTP errors, Dexter probe/transport/command errors, d1-Omni errors),
  plus verifier/decider/STT error paths. Tests: `tests/test_redact.py`.
- **Web UI risky-action approval card.** `SessionConfig.confirm_via_ui` and `confirm_timeout_s` (default 30 s);
  `cli.build_session` enables `confirm_via_ui` for web `--gui` unless `--auto-confirm-risky` is set.
  `WebUiController._install_confirmer` routes the safety guard confirmer to `_ask_confirmation`, broadcasting SSE
  `confirm_request` and waiting for `confirm()` / `POST /api/confirm` to broadcast `confirm_resolved`. Snapshot
  exposes `pendingConfirm`; timeout auto-denies, and `stop()` permanently denies any pending approval while rejecting
  late/concurrent confirms (race-tested). HTTP handlers validate loopback Host/Origin, JSON Content-Type, body
  bounds, chunked rejection, finite constants, and strict field types.
  `web/src/components/ApprovalCard.tsx` renders an accessible `alertdialog` countdown with Deny / Allow once buttons
  (auto-denies at zero, focus trap/restore, Escape deny, announcements); wired through the UI hook/api. Tests in
  expanded `tests/test_webui.py` (approve/deny/timeout/stop/rollback races and API).
- **Static Freefall binary analysis.** `docs/GHIDRA-FREEFALL.md` records a read-only Ghidra MCP analysis of the
  Freefall v0.2.0 Linux AppImage binary; Ghidra MCP is only an external RE tool, not OpenSkydive MCP-server support
  (which remains intentionally deferred/ignored).
- **Live web flight deck UI migration and verification.** `--gui` defaults to React 19 + TypeScript + Vite
  (`web/`) served by stdlib-only HTTP/SSE `openskydive/webui.py` with compiled bundle in
  `openskydive/webui/static/`; Tk remains via `--gui-backend tk` (design:
  `docs/superpowers/specs/2026-12-16-web-ui-migration-design.md`, "Nocturne Flight Deck"). Presence Orb (generated
  bloom mascot, state-reactive motion), Flight Log conversation/action timeline, mode switch, speed slider, listening
  strip, stop, composer/steering, starter prompts, reconnect snapshots, reduced-motion/narrow layouts, bundled local
  fonts, generated cutouts at `web/src/assets/bloom.png` and `web/src/assets/cursor.png`. QA smoke on isolated Xvfb
  confirmed idle/running/completed/dry-run/guide/narrow layouts; `assets/screenshot-gui.png` updated to a 1280×880
  Flight Deck capture (from `/tmp/opencode/webui-qa/done.png`); `README.md`, `CHANGELOG.md`, and `web/README.md`
  updated.
- **Event hook and per-turn `wouldExecute`.** `AgentSession.event_listener` is called safely from `_event` for every
  event (listener exceptions swallowed); `WebUiController` installs a bridging listener, fans events to SSE, and
  keeps turn logs. Each turn preserves `wouldExecute` from the session result in `webui.py` and UI types
  (`web/src/types.ts`), so dry-run previews appear per turn. Tests in `tests/test_webui.py`.
- **Test files added/expanded:** `tests/test_instant.py`, `tests/test_modes.py`, `tests/test_decide.py`,
  `tests/test_redact.py`, `tests/test_voice_decider.py`, `tests/test_webui.py` (expanded),
  `tests/test_cli_controls.py`, `tests/test_verify.py`, `tests/test_verify_session.py`, `tests/test_ollaya.py`,
  `tests/test_hex_stt.py`, `tests/test_gui_voice.py`, `tests/test_overlay_voice.py`, `tests/test_gui_summary.py`,
  `tests/test_safety.py`, `tests/test_replay.py`, `tests/test_providers.py`, `tests/test_frames.py`,
  `tests/test_session.py`, `tests/test_input_backends.py`. Production changes: `openskydive/session.py`,
  `providers.py`, `gui.py`, `webui.py`, `cli.py`, `safety.py`, `replay.py`, `frames.py`,
  `input_backends.py`, `voice.py`, `gui_voice.py` plus new `instant.py`, `decide.py`, `redact.py`, `verify.py`,
  `ollaya.py`, `hex_stt.py`, `web/` (`ApprovalCard.tsx`, types/api/components/styles) and rebuilt `webui/static/`
  (`index-DpIZiYvv.js`).

Freefall's MCP server is **not** incorporated in OpenSkydive; OpenSkydive MCP-server support is intentionally
deferred/ignored, distinct from using Ghidra MCP as an external RE tool for `docs/GHIDRA-FREEFALL.md`.

## 6. Remaining gaps and recommendations for OpenSkydive

Prioritized from the Freefall review; items that landed are marked, and remaining work is listed.

1. **Background targeted input on Linux.** Act inside one target app without moving the pointer, using X11
   AT-SPI/Accessibility actions and Wayland permitted paths/portals, with a working stop monitor and fail-closed
   refusal when target isolation is unavailable. Biggest UX difference vs Freefall.
2. **Token/line-level streaming planner.** Stream provider deltas, parse completed command lines as they arrive, overlap safety assessment, and add
   a StreamGuard equivalent for repeats/reorders/retries; stop a turn on divergence. Today plans are whole lists per
   step.
3. **Typed fast decision backend (partially landed).** The optional `decide.py` layer now covers typed
   `addressed_to_agent`/`intent_complete`/`step_done`/`risk`/`needs_replan`/`target` builders, multilingual risk
   hardening, `MalformedDecisionError`, per-stream caching, and an Ollaya typed backend; remaining: use deciders for
   main planner/safety/done decisions rather than only `--voice-stream` addressing/intent (which still fails open on
   errors), and verify live Ollaya serving once the model download is available.
4. **Local STT, VAD, early action (partial).** Optional external local STT via Hex Parakeet Unified English is
   integrated for CLI/overlay/GUI with faster-whisper fallback (`docs/LOCAL-STT.md`); remaining: bundled/pinned model
   catalog (models external/not bundled), adaptive energy VAD with noise escape, early transcription in
   end-of-speech pause, silence/noise-tag/stop-word filtering, and model-judged partial intent. Keep audio
   transient/no-retention. Consider on-device TTS fallback beyond external binaries.
5. **Safety and secret hardening (partial).** Provider-error redaction, the web approval card (race-safe
   timeout/stop-deny, accessible modal), instant/safety PR deny rules and replay validation landed; remaining:
   non-PR shell obfuscation normalization and typed-line tracking, close/quit/delete/send confirm combos,
   element/dialog name floors with cancel exception, safe-field fast path, fail-closed decider risk + offline floor
   in SafetyGuard, secure-field masking and `frames_held` pausing, first-run recipient disclosure/consent + clear UI
   indicator, keychain/env handling, and timed confirmation outside the web GUI (CLI/Tk).
6. **MCP server (intentionally deferred/ignored).** Freefall's local stdio + localhost bearer-token HTTP bridge
   with observe/run_task/tasks/act/stop/set_mode tools is intentionally not implemented in OpenSkydive and remains
   out of scope; Ghidra MCP usage was only an external RE tool for the binary analysis doc.
7. **Tasks, routines, app notes, memory.** User-visible task store, routine record/replay (target-app scoped, explicit
   confirmation), per-app notes applied only to target/front app and never overriding confirmations, and opt-in
   memory/history with privacy boundaries.
8. **Multi-display and capture gating.** Change-gated frames with heartbeat
   (thumbnail diff + keep-if-changed-or-heartbeat), configurable display selection/multi-display, and
   exclude-app/private-capture where platform permits (respecting Wayland security).
9. **Six-clock benchmark taxonomy.** Instrument observation/transport/inference/dispatch/app_response/feedback per action; record raw runs;
   add offline no-model/no-network scenarios (search/answer/scroll/find/click) and rendered p50/p95 tables while
   keeping recorded live failures visible.
10. **Always-on Live mode.** If pursued, persistent realtime audio+frame session with tool calls
    (act/find/check/say/draw/task), AX-first target resolution, same safety/modes, privacy/local-STT refusal;
    validate real endpoints, keep experimental realtime-audio labeled until then.
11. **Distribution/update trust.** No updater/signing pipeline observed; if packaging later, verify downloads with
    checksums and sign releases (Freefall also ships unsigned apps; general hardening recommendation).
12. **Web UI follow-through.** QA smoke covered the main states and the screenshot/README are updated; remaining:
    onboarding/disclosure/settings surfaces and ongoing browser checks as the deck grows.

## 7. Sources and evidence

**Freefall** (read-only clone `/tmp/opencode/freefall-analysis`, commit `2c67a77efcbe2b9241bc88e3819b78595f016530`,
2026-12-16; MIT):

- `README.md` — features, install, CLI, modes, instant grammar, MCP, providers, local STT, Live, app/UI, onboarding,
  disclosure, safety, FAQ, benchmarks, license.
- `BENCHMARKS.md` — offline method, clocks, scenarios, speed tables,
  raw runs.
- `pyproject.toml`, `LICENSE`, `clients/README.md`, `clients/Cargo.toml`, `clients/linux/Cargo.toml`,
  `clients/linux/src/lib.rs`.
- `src/freefall/instant.py`, `commands.py`, `brain/loop.py`, `brain/stream_guard.py`,
  `brain/prompt.py`, `decide/base.py`, `decide/local.py`, `safety/gate.py`, `clock.py`, `telemetry.py`,
  `capture/gate.py`, `server/session.py`, `live/base.py`, `live/agent.py`, `live/resolve.py`, `mcp/__init__.py`,
  `audio/{voice,vad,early,stt,local_speech,utterance}.py`.
- `app/Sources/FreefallClient/UI/{Theme,BuddyModel,Flight,Overlay}.swift`,
  `app/Sources/FreefallClient/{ClientSession,Speech}.swift`, `app/Sources/FreefallApp/AppState.swift`.
- `docs/{index.html,what-leaves-your-computer/index.html,freefall-vs-openai-skydive/index.html,style.css,install.sh,llms.txt}`.
- Repo: `https://github.com/walidboulanouar/freefall`. User-supplied comparison page: `https://freefall.site/`
  (described as independent/unaffiliated per its footer; not used as implementation evidence).

**OpenSkydive** (worktree `/home/vipul/Project/openskydive`, HEAD `d63aea3` plus current uncommitted changes,
2026-12-16):

- `README.md`, `SPEC.md`, `CHANGELOG.md`, `docs/BENCHMARKS.md` (latest live/E2E/speed/STT sections),
  `docs/ROADMAP.md`, `docs/UPSTREAM.md`, `docs/FREEFALL-OPEN-PRS.md`, `docs/GHIDRA-FREEFALL.md`,
  `docs/LOCAL-STT.md`, `docs/SPEED-OPTIMIZATION.md`, `docs/OLLAYA.md`.
- `openskydive/instant.py`, `decide.py`, `ollaya.py`, `verify.py`, `hex_stt.py`, `gui_voice.py`, `redact.py`,
  `session.py`, `webui.py`, `providers.py`, `safety.py`, `replay.py`, `input_backends.py`, `gui.py`, `cli.py`,
  `voice.py`, `frames.py`.
- `web/` (`src/App.tsx`, `src/components/{PresencePanel,FlightLog,Composer,TopBar,ApprovalCard}.tsx`,
  `src/hooks/useSkydive.ts`, `src/format.ts`, `src/types.ts`, `src/styles.css`, `src/api.ts`,
  `src/assets/{bloom,cursor}.png`) and built bundle `openskydive/webui/static/` (`index-DpIZiYvv.js`).
- `docs/superpowers/specs/2026-12-16-web-ui-migration-design.md`, `web/README.md`,
  `assets/screenshot-gui.png` (updated 1280×880 Flight Deck capture), `README.md`, `CHANGELOG.md`.
- Tests: `tests/test_instant.py`, `tests/test_modes.py`, `tests/test_decide.py`, `tests/test_ollaya.py`,
  `tests/test_redact.py`, `tests/test_verify.py`, `tests/test_verify_session.py`, `tests/test_hex_stt.py`,
  `tests/test_gui_voice.py`, `tests/test_overlay_voice.py`, `tests/test_gui_summary.py`,
  `tests/test_voice_decider.py`, `tests/test_webui.py`, `tests/test_cli_controls.py`, `tests/test_safety.py`,
  `tests/test_replay.py`, `tests/test_providers.py`; fresh full headless suite **793 tests OK (skipped=42)** on
  2026-12-16 (run for this document).
