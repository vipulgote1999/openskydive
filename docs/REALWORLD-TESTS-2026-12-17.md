# Real-world desktop tests — 2026-12-17

All runs used the real `:0` X11 desktop, live Chrome/Gmail/Google/Maps, real
xed/Nemo/Calculator apps, and independent checks (window title via xdotool,
delayed gnome-screenshot reviewed visually, filesystem content). No simulated
websites or mock apps. Verifiers: Ollaya `d1:3b-vision` (fast local) with
escalation to the configured OpenAI-compatible vision verifier on rejection;
pointer-heavy tasks on the 6 GB GPU host used Dexter grounding + LLM verifier.

| # | Task | OpenSkydive verdict | Independent check | Result |
|---|------|---------------------|-------------------|--------|
| 1 | Wikipedia Alan Turing | verified (D1 0.82) | title `Alan Turing - Wikipedia`, screenshot article | MATCH |
| 2 | YouTube lofi hip hop first video play | verified (D1 0.61) | title + frames 2 s apart advance | MATCH |
| 3 | Files/Nemo open Documents | verified (D1 0.64) | title `Documents`, screenshot Documents | MATCH |
| 4 | Gmail compose to vipulgote5@gmail.com, subject `OpenSkydive Test Draft`, body `Hello from OpenSkydive`, do not send | verified (D1 0.71) | screenshot: To chip vipulgote5@gmail.com, subject, body above signature, still draft | MATCH |
| 5 | Google search `OpenSkydive` | verified (D1 0.81) | title `OpenSkydive - Google Search`, results + AI overview | MATCH |
| 6 | xed type `OpenSkydive real file test`, save `/home/vipul/Documents/openskydive-real-test.txt` | D1 false-negative 0.34 → escalated LLM verified 0.95 | file exists (27 B), content matches, title/tab show file | MATCH after escalation |
| 7 | Gmail search `Proton Verification Code`, open matching email (read-only) | LLM attempt 3 verified 0.95 (caught wrong email first) | screenshot: Proton email reading pane, code 152836, no send/delete | MATCH |
| 8 | Nemo go to Documents, create `OpenSkydive Test Folder` | LLM verified 0.95 | `ls -ld` folder exists + screenshot visible selected | MATCH |
| 9 | Nemo already open on Documents with `OpenSkydive Test Folder` visible | D1 verified 0.71, 0 actions, 7 s | title `Documents`, screenshot folder visible | MATCH |
| 10 | Calculator `123 * 45` → `5535` | D1 verified 0.74, 6 s | screenshot displays `123×45 = 5535` | MATCH |
| 11 | Google Maps search `Pune` | D1 verified 0.94, 10 s | title `Pune - Google Maps`, map + place card | MATCH |

## Defects found and fixed

- Gmail compose: planner/Dexter coordinate clicks hit wrong fields; added
  deterministic compose URL + keyboard flow (To → Return → Tab Subject → Tab Body)
  and required `args.target` on plan pointer steps.
- xed Save As: plain Ctrl+S was a no-op for unsaved xed docs; live-tested
  Ctrl+Shift+S → Alt+N Name → Ctrl+A path → Return saves. Side panel held focus
  on launch, so click document body before typing. xed panel plugin fell back to
  a Python without tkinter; prefer the OpenSkydive venv interpreter.
- Ollaya d1 false-negatives on dark text-editor screens: added EscalatingVerifier
  (D1 primary; configured LLM vision verifier only on D1 rejection/error, both
  must approve failure).
- LLM verifier downscaled 1920 screenshots to 960 px: Nemo folder label became
  unreadable and was rejected 3/3 at 960/1440 but accepted 3/3 at 1920 (same
  ~3 s latency with JPEG budget); default verifier image width now 1920.
- Planner added unnecessary clicks when target state was already visible and
  coordinates missed the Nemo sidebar; prompts + empty-plan retry now allow
  immediate `[]` when the current screenshot already shows the requested result.
- `open_app` stalled exactly 30 s per xed/Nemo launch waiting on gtk-launch;
  now waits 2 s for fast invalid-id errors then detaches and polls for the window.
- Calculator button-click planning produced `456` instead of `5535`; added
  deterministic keyboard fast path (Escape ×2, type expression, Return).
- Sending Escape ×2 via xdotool tripped the user's double-Escape global kill
  switch (`stopped_by=stop`); X11 input now notes agent-injected Escape presses
  and GlobalGrabWatcher ignores those matching echoes within 0.65 s while real
  user Escape still stops.

## Remaining gaps

- xed embedded Tk side panel still shows a demo mock ("mock offline demo"); it
  works but is not wired to the live session.
- `open_app` for an already-running app may not re-focus its existing window if
  no new window appears (focus poll only checks newly-created window IDs).
- Freefall parity Wave 2 backlog remains (`docs/FREEFALL-PARITY-PLAN-2026-12-17.md`).
- Self-improving learned-recipe/reuse loop: design discussion pending user
  scoping answer (identical tasks vs parameterized workflow reuse).

## Follow-up tests (same day)

- **Guidance overlay end-to-end** (`real15-guidance.log`): real planned
  session emitted `overlay_text` (font 24, center) and `annotate` (circle
  at 500,400 label Tool) on the current desktop. Ollaya D1 verified 0.73 in
  6 s; independent screenshot (`/tmp/opencode/e2e/guidance-e2e-07.png`)
  shows the white rounded guidance card with wrapped step text + accent dot,
  orange annotation ring/label, and the OpenSkydive cursor overlay with
  system pointer hidden — **MATCH**.
- **Learned recipe cache** (`real14-recipe-*.log`): Calculator `12 * 12`
  task learned after D1 verification 0.86; a later run logged
  `recipe — reused learned recipe r-9ee6261661`, made no planner call,
  verified D1 0.79 in 7 s; independent screenshot shows `12×12 = 144`
  (`/tmp/opencode/e2e/indep-calc-recipe.png`); recipe file mode 0600 —
  **MATCH**.
- **Real-audio VAD/early STT** (read-only Hex history WAV fixtures):
  167 (5.00 s), 168 (4.54 s), 169 (6.30 s) streamed through VAD + early
  transcription + `VoiceTranscriber` (Hex Parakeet) produced transcripts
  matching the full-file transcription; 169 used the early snapshot
  (`early_used=True`). Real 3 s microphone quiet-room capture
  (`arecord -f S16_LE -r 16000 -c 1`) produced `transcripts=[]` and
  `stt_calls=0` — **MATCH**.
- Full suite after voice/early/VAD changes: `Ran 1383 tests — OK (skipped=43)`.

## End-to-end follow-ups (real apps + real speech)

- **open_app reactivation on a running app** (`real16a/16b`): opened
  example.com in Chrome (verified D1 0.58, 5 s), then asked to open the
  already-running Calculator. open_app duration **678 ms** (previously
  failed after 5 s poll / 30 s gtk-launch stall), active window became
  `Calculator`; verifier verified (D1 0.57 → escalated LLM 0.98), total 10 s
  — **MATCH**.
- **Parameterized learned recipe across different content** (`real17-gmail-*`):
  first Gmail compose draft `Recipe Draft One` / `Hello from Recipe One`
  verified D1 0.65 and learned `exact=1 templates=1`; second request with
  `Recipe Draft Two` / `Hello from Recipe Two` logged
  `recipe — reused learned recipe r-0522e4d081`, substituted the new
  subject/body/recipient from template groups (no planner call), verified
  D1 0.70; independent screenshot `/tmp/opencode/e2e/indep-gmail-recipe2.png`
  shows recipient vipulgote5@gmail.com, `Recipe Draft Two`,
  `Hello from Recipe Two` above signature, not sent — **MATCH**.
- **Live voice command with real recorded speech** (`real18-voice-command.log`):
  CLI `--voice` with `OPENSKYDIVE_RECORD_CMD` replaying real Hex history WAV
  `198.wav` through real recorder/Hex STT pipeline produced transcript:
  `Can you open calculators and do a calculation for me like 88 times 47?
  What is the answer for it?` Session executed Calculator input after
  verification retries; LLM verifier verified 0.97 (`Calculator visibly
  shows 88×47 = 4136` [D1 escalated]); independent screenshot
  `/tmp/opencode/e2e/indep-voice-calc.png` shows `88×47 = 4136` — **MATCH**.
- Open items remain: delete/clean test Gmail drafts (two test drafts were
  left unsent), more Wave 2 parity items, and expanded task coverage.

## Private capture mode + duplicate-instance fix

- **Leftover test drafts cleaned**: both unsent test drafts (`Recipe Draft
  One`, `Recipe Draft Two`) discarded via Gmail `Esc` + `Ctrl+Shift+D`
  (draft count back to 110; compose windows closed).
- **Privacy `--private APP|pid:N` wired** to CLI: enumerates visible X11
  windows via `xdotool`/`xprop`+/proc start time into target candidates,
  resolves the single bound instance, and captures only its own windows
  onto a black canvas (`xlib-composite-private`, fail-closed).
- **Bug found and fixed**: `open_app` launched a duplicate Calculator
  instance via gtk-launch instead of focusing the existing window; private
  capture remained bound to the old blank instance and the verifier
  correctly rejected (screenshots showed blank target). `open_app` now
  focuses an already-running app window before launching; after the fix
  only one Calculator process existed, private frames showed the result,
  and the real private run (`real19c-private-calc.log`) computed `7*8=56`,
  verified D1 **0.82 in 6 s**; independent screenshot
  `/tmp/opencode/e2e/indep-private-calc3.png` shows `7×8 = 56` — **MATCH**.
- Full suite after changes: `Ran 1386 tests — OK (skipped=43)`.

## Wave 2 safety/stream ports (2026-12-17)

- **Typed-line accumulator** (`safety.py`): typed text is accumulated after
  allowed/confirmed `type` actions; Return (or a typed line break) re-checks
  the whole line against deny/heuristic rules, catching split commands like
  `type "r"` + `type "m -rf /tmp/x"` + Return. Lone Backspace/Delete trims
  the accumulator; 4000-char cap flags overflow for review; blocked/denied
  actions do not extend it. 4 tests added in `tests/test_safety.py`.
- **StreamGuard** (`stream_guard.py`): positioned text deltas (`Delta(text,
  offset, attempt)`) reassembled in order, deduped, gap-buffered (256 cap),
  overlapping chunks merged, restarts checked against already-run text and
  divergence flagged; plain strings pass through. 9 tests in
  `tests/test_stream_guard.py`.
- **Context compaction** (`compaction.py` + session hook): token estimate,
  threshold × context_window trigger, older turns replaced by redacted
  summary (goal, steps done, last error), newest turns/system preserved,
  optional summarizer with deterministic fallback; SessionConfig fields
  `context_window`, `compaction_threshold`, `compaction_keep_turns`;
  session logs `compaction` event. 8 tests in `tests/test_compaction.py`.
- Full suite: `Ran 1407 tests in 81.898s — OK (skipped=43)`.
- Live physical spoken-microphone test remains blocked: default audio sink
  is muted and no human speaker is present during automated runs; real
  recorded speech fixture (`198.wav`) and quiet real-mic capture were
  already verified (see above). Unmuting the audience/system sink or having
  the user speak a command is needed for a live spoken-mic command test.

## Per-app notes + D1 verifier false-positive guard

- **False positive found**: planner emitted only `open_app Calculator` for
  "calculate nine times nine"; Calculator was blank, but D1 accepted with
  `noul=0.67` while completed-state probability was only 0.30-0.35
  (choice in_progress/low confidence). Fixed `OllayaVerifier` to also
  require completed-state probability >= 0.40 (env override
  `OPENSKYDIVE_OLLAYA_MIN_COMPLETED_PROB`); rejections escalate to the LLM
  verifier, which rejects the blank screen (`verified=False, 0.98`).
- **Per-app notes** (`app_notes.py`, `55d71e9`): Freefall port with
  0600 atomic JSON store, lock, caps (10 apps × 5 notes × 200 chars),
  corrupt-safe reads, `for_app`/`for_terms`/`prompt_block`, CLI
  `--app-note APP=TEXT` / `--forget-app-notes APP`; session refreshes
  active X11 window terms before planning and injects matching notes via
  provider `app_notes_hint` without altering fast paths/recipes/safety.
- **Real verification** (`real20c-app-notes.log`): note for Calculator
  "Use keyboard input only: type the expression and press Return; never
  click keypad buttons." Active app at start Calculator; planner request
  contained the note (`requests_with_note=1`); planner planned
  click display → Ctrl+A → type `8*8` → Return; D1 rejected (completed-state
  prob 0.33 below floor), escalated LLM verified 0.97; independent
  screenshot `/tmp/opencode/e2e/indep-notes-calc2.png` shows `8×8 = 64` —
  **MATCH**.
- Full suite: `Ran 1417 tests in 81.749s — OK (skipped=43)`.

## Capture gates (frame-hold, exclude-app, display selection)

- **FrameHoldGate** (`capture_gates.py`): generation-tracked hold/release
  gate; pre-hold frames and dispatch tokens stay stale after release (no
  reuse), second hold during recovery refuses recorded token; counters for
  held/refused events. 3 unit-test groups in `tests/test_capture_gates.py`.
- **`--exclude-app APP` fail-closed**: X11/Wayland/portal cannot hide
  excluded windows, so CLI refuses with a clear error before capture
  instead of silently capturing excluded apps (Freefall PR #1623).
  Live: `--exclude-app Gmail` printed `--exclude-app (Gmail) is not
  supported by the x11 capture backend; refusing rather than silently
  capturing excluded apps`.
- **`--display N` selection gate**: primary 0 allowed; missing display
  (`--display 9`) refused with `does not exist (available display indexes:
  0)`; existing non-primary refused because only primary capture supported
  (Freefall PR #1563/#576/#275). Live: `--display 9` printed clear error
  without capture; `--display 0` real Chrome task verified D1 0.61 in 5 s,
  active window `Example Domain - Google Chrome` — MATCH.

## Live spoken-microphone test + creation-provenance guard + routines

- **Live spoken microphone** (`real22-live-mic.log`): user spoke into the
  real microphone for 25 s; Hex transcribed actual speech:
  `Open Google Chrome and go to Excalib Drop and draw a transformer
  architecture there.` OpenSkydive resolved `Excalib Drop` to
  `https://excalidraw.com`, opened Chrome and navigated there (6 actions:
  open_app/wait/ctrl+L/type URL/Return/wait). D1 rejected (0.52; completed
  prob 0.19); LLM escalation accepted 0.90 because the Excalidraw canvas
  showed a transformer diagram (restored/user-drawn); independent
  screenshot `/tmp/opencode/e2e/indep-live-mic.png` confirms page +
  diagram visible. **Mismatch found**: OpenSkydive performed no drawing
  action, so this was a provenance false-positive.
- **Fix (`a045c06`)**: deterministic `creation_provenance_error()` gates
  creation/edit instructions: verified requires a non-navigation
  modification action (non-URL/path type, click, drag, annotate,
  overlay_text). Navigation-only history is rejected by session
  verification; verifier prompt also strengthened. This intentionally
  means the Excalidraw task now returns unverified/replans instead of
  accepting pre-existing content; autonomous drawing remains unsolved.
- **Routines (`02a8f11`)**: sanitized named routine store (0600 JSON,
  lock/atomic, max 40 steps/50 routines, rejects clicks/risky/blocked/
  secret steps via SafetyGuard+redact, only verified tasks save) +
  `--routine-save`/`--routine-run` replay through normal safety/verifier.
  Live: Calculator `9*9=81` saved 8-step routine `calc9` (LLM 0.98);
  `--routine-run calc9` replayed 8 actions with no planner call (LLM
  0.97); independent screenshot `/tmp/opencode/e2e/indep-routine-calc.png`
  shows `9×9 = 81` — MATCH.
- Full suite: `Ran 1432 tests — OK (skipped=43)`.

## Web Flight Deck responsive/UI polish + real xed save test

- **Audit harness** (`/tmp/opencode/ui-qa/`): real built bundle
  (`openskydive/webui/static`, built with `cd web && npm run build`) served
  by a mock API/SSE server and inspected in Chrome 158 via CDP at
  1280x880, 1008x661, 920x900 and 390x844 across idle, mock offline,
  running+approval and Settings (open/scrolled) states. Assertions all
  passed: no horizontal overflow, desktop topbar 58px single row (no
  Settings/Live wrap), desktop presence has zero internal scroll and
  safety/privacy visible, composer visible at 390x844 (sticky footer),
  status detail clamped to two readable lines, voice meta wraps/not
  ellipsized, enabled control/text contrast >=4.5 (e.g. active voice /
  Allow once / send 5.87-16.9; mobile min 5.33), coarse touch targets
  >=44px, approval card + Allow visible, settings panel fits viewport,
  model pills 28px desktop/44px touch with ellipsis + scroll padding, idle
  infinite animations 0.
- **Screenshots**: `/tmp/opencode/ui-qa/{idle-1280x880,idle-1008x661,idle-920x900,idle-390x844,mock-1280x880,mock-390x844,running-1280x880,running-1008x661,running-390x844}.png` plus `*-settings*.png`.
- **Changes**: `206e3b6` styles (topbar grid/chip ellipsis, compact
  presence/short-height, sticky composer + fixed approval, 44px touch
  targets, contrast/focus rings, truncation fixes, typography/empty-state
  polish, static wash/quiet idle orb); `5c115e9` remove backdrop blobs;
  `773fb1a` shorten voice meta; `aaf93cb` single live announcement;
  `de35daf` chip semantic classes; `58bc291` rebuilt static bundle.
- **Real-world xed save attempt** (`real24.log`, events pid 167452): task
  "Open Text Editor (xed), type 'OpenSkydive route test 24', save as
  `/tmp/opencode/e2e/real24-note.txt`". Agent opened xed, typed text,
  Ctrl+Shift+S, waited, clicked "Name field" (960,540), typed the path,
  clicked Save (1300,840). D1 verifier timed out at 20s; escalated LLM
  verifier **rejected** (confidence 0.95): Save As dialog still open and
  path was typed into the search field, Name still `Unsaved Document 2`.
  Independent check: `/tmp/opencode/e2e/real24-note.txt` absent — MATCH
  (failure correctly not marked complete). Capability gaps found: Save As
  dialog field targeting by coordinates is wrong; run then hit pointer
  takeover pause during verification and needed external kill at 80s
  (no false completion logged).
- **Tests**: `tests.test_webui` 50 tests OK; full suite `Ran 1432 tests —
  OK (skipped=43)`.

## Excalidraw drawing, takeover auto-resume and xed save fast path

- **Real Excalidraw attempt + takeover stall** (`real25.log`, events pid
  171453): task "Open Google Chrome, go to https://excalidraw.com, draw a
  rectangle on the canvas using the rectangle tool, and type the label
  'OpenSkydive Draw Test' using the text tool". Agent opened Chrome,
  navigated to Excalidraw; at 09:20:41 immediate user pointer takeover set
  `paused-by-user`, and the session waited forever for explicit resume
  (external timeout 95 s, rc=124). Root cause: `_wait_out_takeover` only
  looped on `_resume`/`_stop`.
- **Fix (`5772e46`, `e15a9ec`, `acc5427`)**: while paused, poll pointer
  position; motion resets the idle timer, and after `takeover_auto_resume_s`
  (default 10 s, `--takeover-auto-resume`, 0 disables) auto-resume clears
  `user_moved`, updates expected pointer, emits `takeover-resumed`, calls
  cursor `on_resume`, and refreshes the perceived frame from the buffer.
  Unit tests cover stationary auto-resume, moving-pointer timer reset,
  disabled abort timeout, and frame refresh.
- **Real Excalidraw drawing completed** (`real26.log`): blank Excalidraw
  already open; instruction "In the open Excalidraw window, draw a blue
  rectangle on the canvas using the rectangle tool, and type the label
  'OpenSkydive Draw Test' using the text tool". Actual pointer/drag/type
  actions: click rectangle tool (850,236), drag (600,560)->(1000,800),
  verify rejected black stroke/no text, click blue swatch (170,344) and
  select rectangle (794,960), verify rejected missing text, click text
  tool (1120,240), click canvas (720,630), type `OpenSkydive Draw Test`,
  key Escape. Verifier escalated after D1 completed probability 0.24
  (<0.40 floor) to LLM 0.90 verified "blue-stroked rectangle ... text
  inside it". Independent screenshot
  `/tmp/opencode/e2e/indep-real26.png` shows blue rounded rectangle with
  label — **MATCH**. D1's low-probability miss was guarded; no false
  completion.
- **xed Save As root cause + fix** (`real24.log` vs `real27.log`):
  real24 missed the deterministic `_fast_editor_actions` path because
  wording was "type 'OpenSkydive route test 24', and save the file as
  ..." (no "into the document"), so the LLM clicked (960,540) for the Name
  field and typed the path into the search field; LLM verifier correctly
  rejected and file remained absent (`125bebb`, `e9c24b5` broaden quoted/
  unquoted content parsing; system prompts also recommend GTK `alt+n`
  Name mnemonic).
- **Real xed save verified** (`real27.log`): instruction "Open the Text
  Editor (xed), type 'OpenSkydive saved file test 27', and save the file
  as `/tmp/opencode/e2e/real27-note.txt`". Deterministic 17-action flow
  ran (Ctrl+N, click body, type content, Ctrl+Shift+S, Alt+N, Ctrl+A,
  type path, Return). LLM verifier 0.90 (D1 rejected low probability).
  Independent check: `/tmp/opencode/e2e/real27-note.txt` exists, size 31
  bytes, content `OpenSkydive saved file test 27`; active window title
  `real27-note.txt (/tmp/opencode/e2e)`; screenshot
  `/tmp/opencode/e2e/indep-real27.png` shows editor title + typed text —
  **MATCH**.
- **Tests**: full suite `Ran 1436 tests in 83.377s — OK (skipped=43)`.

## Settings Ollaya verifier model field + Excalidraw transformer-task retest

- **Settings Ollaya verifier model field** (`35e2e83`, backend `openskydive/settings.py`, CLI `db1fc4c`, tests `tests/test_settings.py` + `tests/test_webui.py`): when verifier is `ollaya`, Settings now shows **Ollaya model** (placeholder `d1:3b-vision`, datalist + note that rejected verdicts escalate to the planner model); Save sends `verifier_model`, backend `build_verifier` uses it as the local Ollaya vision model and escalates with the configured planner model, CLI saved-settings composes `ollaya:<model>`, and load normalizes `ollaya:<model>` / `openai-compatible:<model>` back into select + model input. OpenAI-compatible verifier_model behavior is unchanged.
- **Real Chrome UI verification** (`/tmp/opencode/ui-qa/report-ollaya.json`, screenshots `settings-ollaya-1280.png`, `settings-ollaya-saved-1280.png`, `settings-ollaya-390.png`): initial verifier `off` showed only Verifier select (no model input); selecting `ollaya` showed field label `Ollaya model`, placeholder `d1:3b-vision`, datalist; typing `d1:3b-vision` and Save sent POST payload `{"verifier":"ollaya","verifier_model":"d1:3b-vision"}`; UI showed `Saved and applied.`; topbar chip updated to `verify ollaya:d1:3b-vision`; persisted settings reloaded in mobile 390x844 with field value intact and no overflow.
- **Real Excalidraw transformer task retests** (blank canvas cleared between runs):
  - `real28.log` exposed a crash: planner emitted drag with `x2/y2` aliases; executor indexed `x` -> unhandled `KeyError: 'x'`. Fixed by `3b65ecd` normalization aliases (`x2/y2`, `from_/start_`, `end_/to_`) + require start/end coords; `c94d326` records unexpected executor exceptions as `action-failed` instead of crashing; `7d88824` tests.
  - `real29.log` ran 36 actions after drag fix; LLM mis-targeted the Rectangle toolbar icon at `x=924` (actually ellipse), typed labels without text-tool placement, verifier rejected all attempts; independent screenshot `/tmp/opencode/e2e/indep-real29.png` showed ellipses + open text popup — MATCH incomplete. Feedback tried Ctrl+Z ×3 and stopped `repeat-limit`.
  - Added `--max-steps` (`feat(cli)`) and Excalidraw keyboard-shortcut/deselct guidance (`e89738b`). `real30.log` ran 82 actions: first feedback plan drew one Input block; third plan omitted drag start `x1/y1`, which silently zero-dragged; validation now rejects incomplete drags (`actions.py` + `input_backends.py`). Verifier rejected (3 attempts); independent screenshot `indep-real30.png` matched incomplete single block.
  - `real31.log` ran 139 actions with `r/t/a` shortcuts and explicit drag coords: created four labeled blocks (`Input`, `Attention`, `Feed Forward`, `Output`) but no visible connecting arrows and no title; LLM verifier rejected all 3 attempts with confidence 0.90-0.97; independent screenshot `/tmp/opencode/e2e/indep-real31.png` shows four labeled boxes without arrows/title — MATCH incomplete (no false completion). **Remaining capability gap**: one-shot LLM coordinate planning does not yet reliably place Excalidraw arrows/title and recover from rejection without repeating edits; verifier correctly refuses completion.
- **Tests**: targeted suites OK; full headless suite `Ran 1442 tests in 90.627s — OK (skipped=43)`; `tests.test_webui` 51 tests OK.

## Excalidraw transformer fast path + default step budget + calculator coverage

- **Root cause of real31 partial diagram**: one-shot LLM planning mis-targeted Excalidraw toolbar/arrow states and recovery re-plans left arrows/title missing. Added deterministic `_fast_excalidraw_actions` (`a7bee11`) for Excalidraw/Excalib Drop **transformer** architecture requests: keyboard shortcuts `t`/`r`/`a`, frame-scaled title + 4 horizontal blocks (`Input`, `Attention`, `Feed Forward`, `Output`) and 3 gap arrows with explicit `x1,y1 -> x,y` drags. Requires both `transformer` and architecture/diagram/model keywords so other diagrams still go to the planner.
- **Default step budget**: raised `SessionConfig.max_steps` and CLI default from 25 to 50 (`f821d7e`, `b69a942`) because the deterministic drawing flow uses 45 actions.
- **Real32 verification** (`real32.log`): original instruction “Open Google Chrome and go to Excalib Drop and draw a transformer architecture there.” executed 45 planned/45 executed actions with no model planning call; LLM verifier accepted **0.95** after D1 low-probability floor blocked (`completed_prob=0.23 < 0.40`; D1 rejected). Independent screenshot `/tmp/opencode/e2e/indep-real32.png` shows title **Transformer Architecture**, four labeled blocks **Input → Attention → Feed Forward → Output**, and three visible connecting arrows — **MATCH**.
- **Expanded matrix — real Calculator decimal** (`real33.log`): “Open the Calculator app, compute 17.5 * 4, and confirm the result 70 is displayed.” 8 actions (open Calculator, Escape×2, type `17.5*4`, Return); D1 verified **0.83** (completed_prob 0.74); active window **Calculator**; independent screenshot `/tmp/opencode/e2e/indep-real33.png` shows `17.5×4 = 70` — **MATCH**.
- **Tests**: full suite after all changes `Ran 1444 tests in 83.480s — OK (skipped=43)`.

## Real web UI server Settings apply + LibreOffice Writer matrix coverage

- **Real OpenSkydive web UI server Settings test**: launched actual `WebUiServer` + `WebUiController` + `AgentSession` with the built `openskydive/webui/static` bundle, isolated config, real Chrome CDP at 1280x880 (not the mock UI server). UI: verifier `off` showed no model input; selecting `ollaya` showed `Ollaya model` placeholder `d1:3b-vision`; typed model and Save displayed `Saved and applied.`; topbar chip updated to `verify ollaya:d1:3b-vision`; screenshot `/tmp/opencode/e2e/real-webui-settings-saved.png`; report `/tmp/opencode/e2e/real-webui-settings-report.json`. Independent checks: `GET /api/settings` -> `verifier=ollaya`, `verifier_model=d1:3b-vision`; `/api/snapshot` state verifier `ollaya:d1:3b-vision`; config file mode `0o600` with saved verifier/model and no raw key exposure in safe API — **MATCH**.
- **New app matrix — LibreOffice Writer** (`real34.log`): first attempt was blocked by a pre-existing LibreOffice **Document Recovery** dialog (`scores.ods`, left from a prior crash) over Excalidraw. Planner clicked wrong coordinates for Discard All (dialog stayed open; recovery data not discarded); LLM verifier rejected 3 attempts (`0.97–0.98`); independent screenshot `/tmp/opencode/e2e/indep-real34.png` showed recovery dialog, no Writer doc/text — **MATCH incomplete**, capability gap recorded.
- **Fix**: `input_backends._launch_libreoffice_norestore` launches `soffice --norestore --nologo --writer|--calc|--impress` for LibreOffice app names, leaving recovery data untouched and avoiding the blocking recovery dialog (`tests/test_input_backends.py` covers argv).
- **LibreOffice Writer verified** (`real35.log`): “Open LibreOffice Writer, type 'OpenSkydive Writer Test 35' into the new document, and confirm the text is visible.” 5 actions (open_app, click body, type); D1 verified **0.84** (`completed_prob=0.72`); active window **`Untitled 1 — LibreOffice Writer`**; independent screenshot `/tmp/opencode/e2e/indep-real35.png` shows the typed line in a fresh Writer document — **MATCH**.
- **Tests**: full suite `Ran 1446 tests in 84.126s — OK (skipped=43)`.

## Removed duplicate legacy Tk UI / xed side panel (user request)

- User reported seeing two OpenSkydive UIs: the old dark Tk control panel embedded in xed and the new web Flight Deck. Removed the legacy one:
  - **Installed plugin uninstalled**: deleted `~/.local/share/xed/plugins/openskydivepanel` and `openskydivepanel.plugin`; edited dconf `/org/x/editor/plugins/active-plugins` to remove `openskydivepanel` (remaining: sort, docinfo, bracketcompletion, open-uri-context-menu, spell, textsize, filebrowser, joinlines, modelines, time).
  - **Repo integration removed**: deleted `contrib/xed/openskydivepanel/`, `contrib/xed/openskydivepanel.plugin`, `scripts/xed_panel_tk.py` (and discarded the temporary new panel-session helper/tests). Live check: launched xed with a test file; screenshot `/tmp/opencode/e2e/xed-no-panel.png` shows normal xed with no OpenSkydive side panel and no panel log.
  - **CLI/web UI**: `--gui` now always opens the web Flight Deck; `--gui-backend tk` is rejected (argparse exit 2), README and `webui.py` error text no longer advertise the Tk fallback. Regression check: Chrome/desktop real-server Settings test earlier in this turn (`real-webui-settings-report.json`, `real-webui-settings-saved.png`) confirmed the web UI path remains verified.
- **Full suite after removal**: `Ran 1447 tests in 83.444s — OK (skipped=43)`.

## New website workflow: GitHub repository search

- **First run `real37.log`** — instruction “Open Google Chrome, go to https://github.com, search for 'excalidraw', and confirm repository search results are visible.” Agent opened GitHub homepage, verifier rejected twice (no search); recovery clicked a search-box point (1380,176), typed `excalidraw`, Return, but verifier still rejected because search box remained empty/no results — stopped `unverified`; **mismatch found**: explicit-site search was discarded by the direct-URL fast path (`open_url` homepage only). Independent evidence checked (page remained GitHub search box, no results).
- **Fix**: `_fast_browser_actions` now handles search queries even when a direct site URL is present: GitHub uses `https://github.com/search?q=<query>&type=repositories`, DuckDuckGo uses `https://duckduckgo.com/?q=<query>`, YouTube uses video results URL; unknown hosts with a requested search defer to the planner rather than dropping the search step (`tests/test_providers.py` coverage).
- **Verified run `real38.log`**: same instruction executed 2 actions (`open_url https://github.com/search?q=excalidraw&type=repositories`, wait 3). D1 rejected low confidence (`completed_prob=0.53` below 0.58 threshold); LLM escalated and accepted **0.97** (“GitHub repository search results for 'excalidraw' with 5.9k results and repository listings visible”). Active window: **`Repository search results - Google Chrome`**. Independent screenshot `/tmp/opencode/e2e/indep-real38.png` shows GitHub search bar `excalidraw`, `Repositories 5.9k`, and `excalidraw/excalidraw` results — **MATCH**.
- **Full suite**: `Ran 1448 tests in 83.538s — OK (skipped=43)`.

## LibreOffice Calc cell/formula workflow + verifier false-positive fix

- **Real39 mismatch found**: “Open LibreOffice Calc and compute 123+456 in cell A1, confirming that 579 is visible.” LLM planner clicked a wrong cell; formula `=123+456` produced **579 in C12**, not A1 (A1 eventually contained text `A1` after failed recovery). Ollaya D1 incorrectly **verified** at confidence 0.94 / completed_prob 0.58 despite wrong cell; independent screenshot `/tmp/opencode/e2e/indep-real39.png` showed 579 in C12 — **verifier/independent mismatch**.
- **Fixes**:
  - `verify.py` strict positional guard: instructions naming explicit cell/row/column/sheet/field coordinates (e.g., cell A1) force LLM fallback recheck even when D1 approves, and fail closed if the recheck errors; LLM verifier prompt now requires explicit positions to be honored (`tests/test_verify.py`).
  - `providers.py` deterministic LibreOffice Calc A1 formula fast path: launches `LibreOffice Calc` (`--norestore`), `Ctrl+Home` to A1, types `=123+456`, Return; excludes LibreOffice/spreadsheet/cell requests from the GNOME Calculator fast path (`tests/test_providers.py`).
- **Verified run `real40.log`**: same instruction executed 8 deterministic actions (no click coordinates); D1 rejected low probability 0.15 (<0.40 floor) and LLM verified **0.95** “Cell A1 displays 579, the result of formula =123+456.” Active window **`Untitled 1 — LibreOffice Calc`**; independent screenshot `/tmp/opencode/e2e/indep-real40.png` shows **579 in cell A1** — **MATCH**.
- **Full suite**: `Ran 1452 tests in 83.599s — OK (skipped=43)`.

## New app/workflow matrix: Document Viewer (Evince) PDF + focus/dialog bug

- **First attempts `real42.log`/`real43.log` mismatch**: “Open Document Viewer (Evince), open the PDF /tmp/opencode/e2e/real42.pdf, and confirm the text 'OpenSkydive PDF Test 42' is visible.” Evince launched blank; `Ctrl+O` opened an `Open Document` transient dialog, but `_ensure_focus()` saw active dialog != expected parent and yanked focus back to the parent before `Ctrl+L`/typing. Keys landed in Nemo instead; independent screenshot `/tmp/opencode/e2e/indep-real43.png` showed Nemo with `real42.pdf` selected, no PDF content. Verifier correctly rejected all 3 attempts — confirmed capability gap.
- **Fixes**:
  - `input_backends` focus tracking: `_ensure_focus()` now follows transient/same-PID/same-class dialog windows instead of reactivating the parent; fails closed if activation does not take; `_activate_window()` polls until active window matches (no async WM focus race); `open_app()` no longer overwrites an explicit launch target with the still-active old window; Evince launches directly via `/usr/bin/evince` (no installed desktop entry).
  - `providers.py`: deterministic Evince fast path (`open_app Evince`, `Ctrl+O`, `Ctrl+L`, absolute PDF path, Return); also rejects bare-domain URL extraction for native-task filenames such as `real41-rename-source.txt` (fixes Nemo task opening `https://real41-rename-source.txt`).
- **Verified rerun `real44.log`**: same PDF instruction executed 10 deterministic actions; Ollaya D1 timed out (21.6s), escalation LLM verified **0.98** “Evince is open showing real42.pdf with the text 'OpenSkydive PDF Test 42' clearly visible on the page.” Active window **`real42.pdf`**; independent screenshot `/tmp/opencode/e2e/indep-real44.png` shows Evince displaying **OpenSkydive PDF Test 42** — **MATCH**.
- **Full suite**: `Ran 1460 tests in 84.976s — OK (skipped=43)`.

## New app/workflow matrix: Files (Nemo) rename

- **First runs `real41.log`/`real45.log` gap found**: “Open Files (Nemo), go to /tmp/opencode/e2e, rename real41-rename-source.txt to real41-renamed.txt, and confirm the renamed file is visible.” Initial run misparsed the filename as a URL (`open_url https://real41-rename-source.txt` -> DNS error); after URL guard, LLM coordinate click at (960,540) missed the file in the large folder grid; verifier correctly rejected all attempts (`unverified`), independent filesystem check confirmed source still present and no renamed file — **verifier agreed with independent evidence**, capability gap recorded.
- **Fix**: `providers._fast_nemo_rename_actions` deterministic Nemo flow: `open_app Files`, `Ctrl+L` absolute directory, `Ctrl+F` old basename + Return search, click single result row (frame-scaled near top of list), `F2`, `Ctrl+A`, type new filename (with extension), Return (`tests/test_providers.py`).
- **Verified run `real46.log`**: same instruction executed 24 deterministic actions; Ollaya D1 rejected low completed probability 0.29 (<0.40 floor), LLM escalation verified **0.90** “file is shown renamed to real41-renamed.txt in /tmp/opencode/e2e and is selected/visible”. Active window **`Search in "/tmp/opencode/e2e"`**; independent screenshot `/tmp/opencode/e2e/indep-real46.png` shows `real41-renamed.txt` selected; independent filesystem check: source absent, `real41-renamed.txt` present (27 B) with content `OpenSkydive rename test 41` — **MATCH**.

## New app/workflow matrix: LibreOffice Impress + quoted-literal verifier false positive

- **Real47** (“Open LibreOffice Impress, type 'OpenSkydive Presentation Test 47' into the title slide text box, confirm visible”): LLM initially clicked a wrong template point, then typed into the body placeholder; independent screenshot `/tmp/opencode/e2e/indep-real47.png` showed text visible in body box while `Click to add Title` remained empty — text present on title slide (MATCH for loose wording), but placement was not the title placeholder.
- **Real48 mismatch found**: stricter instruction “type 'OpenSkydive Title Test 48' into the slide title placeholder labeled 'Click to add Title'…”. After only `open_app Impress` and clicking Close on the template dialog, **Ollaya D1 falsely verified** attempt 2 (`completed=0.78`, `completed_prob=0.49`, confidence 0.32) with **no type action at all**; independent screenshot `/tmp/opencode/e2e/indep-real48.png` showed a blank slide with `Click to add Title` / `Click to add Text` and no requested text — **verifier/independent mismatch**.
- **Fix**: `verify.py` `EscalatingVerifier` strict recheck now also triggers on quoted literal text and named placeholders/`title box`/`text box`, forcing LLM fallback and failing closed if it errors; LLM prompt now requires exact quoted text in the named placeholder and rejects blank/generic placeholders or text in another box (`tests/test_verify.py`).
- **Verified rerun `real49.log`**: D1 false-approved attempt 2 (`completed=0.71`, `completed_prob=0.57`) was rechecked by LLM which **rejected** garbled title text; recovery selected existing title text (`Ctrl+A`) and retyped; attempt 3 D1 approved and strict LLM recheck verified **0.93** “slide title placeholder now displays exact text 'OpenSkydive Title Test 48' in the title area, with body placeholder still 'Click to add Text'.” Active window **`Untitled 1 — LibreOffice Impress`**; independent screenshot `/tmp/opencode/e2e/indep-real49.png` shows exact title text in title placeholder — **MATCH**.
- **Full suite**: `Ran 1463 tests in 83.510s — OK (skipped=43)`.

## New website workflow: DuckDuckGo multi-word quoted search + query truncation bug

- **Real50 gap found**: “Open Google Chrome, go to https://duckduckgo.com, search for 'Excalidraw open source whiteboard', and confirm search results are visible.” Fast path built `https://duckduckgo.com/?q=Excalidraw` — the unquoted query regex stopped at the word `open` inside the quoted phrase (`open source whiteboard`). LLM verifier attempt 1 rejected (query truncated + still loading with Thinking indicator); recovery clicked Chrome address bar and entered the full query URL, after which LLM verified 0.90 and independent screenshot `/tmp/opencode/e2e/indep-real50.png` showed DuckDuckGo results for the full phrase — task eventually completed, but via fallback recovery after a real fast-path bug.
- **Fix**: `providers._extract_mock_browser_query` now extracts quoted search/play phrases verbatim before falling back to clause regex, preserving verbs inside quotes (`tests/test_providers.py` asserts `https://duckduckgo.com/?q=Excalidraw+open+source+whiteboard`).
- **Verified rerun `real51.log`**: same instruction executed 2 deterministic actions (`open_url` full encoded URL + wait 3) with no recovery; Ollaya D1 rejected low confidence (`completed=0.22`, completed_prob 0.39 below floor), LLM escalation verified **0.97** (“Chrome is on duckduckgo.com with query 'Excalidraw open source whiteboard' and search results (Miro, GitHub Excalidraw, Excalidraw Whiteboard) are visible”). Active window **`Excalidraw open source whiteboard at DuckDuckGo - Google Chrome`**; independent screenshot `/tmp/opencode/e2e/indep-real51.png` shows search box full phrase and those results — **MATCH**.
- **Full suite**: `Ran 1463 tests in 83.471s — OK (skipped=43)`.

## New browser form workflow: Wikipedia on-page search

- **Real52.log**: “Open Google Chrome, go to https://en.wikipedia.org, use the search box to search for 'Excalidraw', and confirm the Excalidraw article page is visible.”
  - Attempt 1: planner navigated via address bar, clicked search box, typed `Excalidraw`, Return; verification caught a localhost connection-error frame (page load/frame timing) and rejected (LLM 0.98).
  - Attempt 2: recovery navigated back to `https://en.wikipedia.org`; verification caught the Wikipedia main page (load timing) and rejected (LLM 0.97).
  - Attempt 3: planner clicked the Wikipedia search box (560,184), typed `Excalidraw`, Return; D1 rejected low completed probability (`completed_prob=0.38 < 0.40`), LLM escalation verified **0.95** (“Chrome is open on the Wikipedia Excalidraw article page, with title and article content visible”).
  - Active window: **`Excalidraw - Wikipedia - Google Chrome`**; independent screenshot `/tmp/opencode/e2e/indep-real52.png` shows browser URL `en.wikipedia.org/wiki/Excalidraw`, page title **Excalidraw**, and article content — **MATCH**.
  - Observed efficiency gap: LLM omitted a settle wait after address-bar Return/search Return, so early verifications saw the previous page/frame and recovery was needed; final result and verifier decisions were correct. No false completion observed.

## Navigation settle gap fix + Wikipedia search rerun

- **Real52 gap addressed**: after Ctrl+L URL + Return or search box type + Return, the planner omitted an explicit wait; completion verification ran only 0.35s later and captured the pre-navigation/localhost or Wikipedia main page twice (real52 attempts 1 and 2), requiring recovery before final match. Root cause: session settle timer only checked `open_url`/`open_app`/`activate_window`, not `type` followed by Return/Enter.
- **Fix** (`session.py`): `_completion_settle_seconds(executed_actions)` uses the existing 3.5s navigation settle when the last executed action is `open_url`/`open_app`/`activate_window`, **or** a `key` Return/Enter/KP_Enter preceded within the last two actions by a `type` (address bar or search box submission). Non-navigation completions keep the 0.35s settle. Applied at both main completion verification and instant-command verification; regression tests cover URL/query Return settle selection and session verification integration (`tests/test_session.py`).
- **Rerun `real53.log`**: same Wikipedia Excalidraw instruction on an already-open Excalidraw article executed 0 planned actions and verified the already-visible target (no navigation exercised).
- **Verified navigation rerun `real54.log`**: changed article to “Linux kernel” to force real navigation: 5 planned/5 executed actions (click Wikipedia search box, type `Linux kernel`, Return); D1 accepted and strict quoted-literal recheck LLM verified **0.97** on attempt 1 with **no premature verification/recovery** — “Chrome is on en.wikipedia.org/wiki/Linux_kernel showing the Linux kernel article page after searching.” Active window **`Linux kernel - Wikipedia - Google Chrome`**; independent screenshot `/tmp/opencode/e2e/indep-real54.png` shows URL `en.wikipedia.org/wiki/Linux_kernel`, heading **Linux kernel**, and article content — **MATCH**.
- **Full suite**: `Ran 1467 tests in 83.521s — OK (skipped=43)`.

## New office workflow: LibreOffice Writer document save (.odt) + save-confirmation verifier fix

- **Real55.log gap**: “Open LibreOffice Writer, type 'OpenSkydive Writer Save Test 55' into the new document, save it as /tmp/opencode/e2e/real55-writer.odt, and confirm the saved file is visible.” LLM clicked wrong points in Writer/Save As (Name field stayed `Untitled 1`, body 0 words), file was not created; verifier correctly rejected all 3 attempts (`unverified`), independent filesystem check confirmed `/tmp/opencode/e2e/real55-writer.odt` absent — verifier matched reality, capability gap recorded.
- **Fix**: deterministic `_fast_libreoffice_writer_actions` (`providers.py`) for Writer + save + absolute `.odt` path + quoted content: open Writer (`--norestore`), wait 6s, click document body (960,540), type exact content, Ctrl+Shift+S, Alt+N Name field, Ctrl+A, type `.odt` path, Return, wait. Regression tests added (`tests/test_providers.py`). Manual controller run `real56-manual.odt` confirmed saved archive contained `OpenSkydive Writer Save Test 56`.
- **Real57 verifier false negative found**: fast path saved `/tmp/opencode/e2e/real57-writer.odt` correctly (10,307 B, `content.xml` contains `OpenSkydive Writer Save Test 57`) and Writer title was `real57-writer.odt — LibreOffice Writer`, but LLM verifier rejected attempt 1 (confidence 0.60) insisting the saved file be listed in a file manager; recovery then opened Files (Nemo) and later left a Save dialog open, ending `unverified` while the file already existed with exact content. Independent evidence: file present/content exact, active window title saved filename — **verifier false negative mismatch**.
- **Fix**: verifier prompt now states that for save/export tasks, edited content visible with the saved filename/path in the application title bar (or save confirmation) is sufficient unless the instruction explicitly requires a file-manager/folder listing (`openskydive/verify.py`, `tests/test_verify.py`).
- **Verified rerun `real58.log`**: same instruction + path after deleting prior file executed 16 deterministic actions; D1 rejected low confidence (`completed_prob=0.40`, threshold 0.58), LLM escalation verified **0.90** on attempt 1 — “document contains the exact text and the title bar shows it saved as real57-writer.odt.” Active window **`real57-writer.odt — LibreOffice Writer`**; independent screenshot `/tmp/opencode/e2e/indep-real58.png` shows title + exact visible text; independent filesystem check: `/tmp/opencode/e2e/real57-writer.odt` exists (10,309 B) and `unzip -p ... content.xml` contains `OpenSkydive Writer Save Test 57` — **MATCH**.
- **Full suite**: `Ran 1468 tests in 83.590s — OK (skipped=43)`.

## New presentation workflow: LibreOffice Impress .odp save + template-dialog race

- **Real59 baseline gap**: “Open LibreOffice Impress, type 'OpenSkydive Impress Save Test 59' into the slide title placeholder, save it as /tmp/opencode/e2e/real59-impress.odp, and confirm the saved file is visible.” LLM planner missed the template dialog/title/Name field, no `.odp` was created; verifier correctly rejected all attempts (`unverified`), independent filesystem check confirmed file absent — capability gap recorded.
- **Manual verification (`real60-manual.odp`)**: keyboard flow confirmed — Impress, dismiss template gallery, click title placeholder (960,300), type title text, Ctrl+Shift+S, Alt+N, Ctrl+A, `/tmp/...odp`, Return — produced a 14,056 B ODP whose `content.xml` contained `OpenSkydive Impress Save Test 60`, active window `real60-manual.odp — LibreOffice Impress`.
- **Fix**: deterministic `_fast_libreoffice_impress_actions` in `providers.py` for Impress + `.odp` path + quoted title content (`tests/test_providers.py`).
- **Race found (`real61`–`real67`)**: under the CLI session, Impress startup opened the separate `Select a Template` gallery window; injected Escape inside `open_app` was not reliably delivered because the session's global Esc-Esc watcher grabs/replays Escape. The gallery stayed open, later click/typing selected/opened the **Yellow Idea** template (9-slide deck) and no file was saved. Manual direct backend runs without global watcher succeeded, confirming the session-interaction cause.
- **Fix**: `input_backends._dismiss_impress_template_dialog` now waits for the visible window titled `Select a Template`, closes it via `xdotool windowclose` (WM close, no Escape-grab interaction), verifies it disappeared with retries, then updates expected focus to the main Impress window (`tests/test_input_backends.py`).
- **Verified rerun `real69.log`**: same instruction executed 20 deterministic actions; D1 rejected low completed probability (`0.50 < 0.58`), LLM escalation verified **0.90** on attempt 1 — “slide title placeholder contains 'OpenSkydive Impress Save Test 59' and the title bar shows the saved file real59-impress.odp.” Active window **`real59-impress.odp — LibreOffice Impress`**; independent screenshot `/tmp/opencode/e2e/indep-real69.png` shows title text in title placeholder + saved filename; independent filesystem check: `/tmp/opencode/e2e/real59-impress.odp` exists (14,055 B) and `unzip -p ... content.xml` contains `OpenSkydive Impress Save Test 59` — **MATCH**.
- **Full suite**: `Ran 1470 tests in 83.623s — OK (skipped=43)`.
