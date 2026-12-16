# Computer-Use (skill + computer-control MCP) Review — 2026-12-16

**Question:** what does the installed `computer-use` skill / `computer-control` MCP
server do, how fast is each step, and what (if anything) should OpenSkydive
steal from it?

**Method / constraints obeyed:** skill loaded via the skill tool
(`computer-use`, base `~/.config/opencode/skills/computer-use`); MCP tool
schemas read via Code Mode `search(...)` for the `computer-control` namespace
(16 tools); upstream source read in the uv cache
(`computer_control_mcp-0.3.18`, `core.py` / `screen_overlay.py`); three
**read-only** probes measured live on `DISPLAY :0` (1920×1080) — `list_windows`
×2, `get_screen_size`, `take_screenshot` ×2. **No clicks, no typing, no window
activation, no OCR run** (another worker was using the display; OCR's own
docstring prices it at ~20 s, so it was not a "cheap" probe). llama-server
(:18080) and dexter-server (:18765) untouched. This is the correct architectural
comparator set: it is a *hosted/frontier-LLM-in-the-loop* agent, i.e. the same
family as our deepseek chat planner, not the same family as D1/Dexter.

## TL;DR

| Aspect | computer-control MCP | OpenSkydive (today) |
|---|---|---|
| Loop owner | The LLM (me). Server has no loop, no state between calls except the physical desktop | `AgentSession.run_instruction` owns the loop locally (`session.py:489`) |
| Perception | Pull screenshots, one full frame per tool call (`mss`), optional RapidOCR | Continuous producer thread → `LatestFrameBuffer`, latest-only (`frames.py:76,405`) |
| Grounding | LLM eyeballs pixels; OCR boxes as text fallback | Dexter gesture model (0.65 s/call), D1 grid (0.2 s/step), planned-hybrid |
| Step latency | Screenshot alone measured **271–431 ms** here; full step is seconds (LLM turn per action) | D1 0.2 s, Dexter 0.65 s, local pipeline ~51 ms |
| Safety | Prompt-level rules in the skill text; server executes anything; pyautogui FAILSAFE corner-abort | `SafetyGuard.authorize` per action before execution (`safety.py:418`), deny-by-default confirmer |
| Takeover | None detected server-side; batches keep firing | Pointer-drift detection + pause, user wins (`session.py:237,245`) |

**Verdict:** do not adopt its loop architecture — it is deepseek-class (seconds
per step) with a measured screenshot tax that alone exceeds an entire D1 step.
Steal **one** cheap thing (planner-visible window list + `activate_window`,
building on plumbing we already have), consider passive crop/zoom grounding
second, and take OCR only as a narrow, off-by-default, region-cropped tertiary
fallback. Everything else is either already in OpenSkydive in a better form or
a regression.

---

## 1. Perception: how it sees, and what a "step" is

### 1.1 Channels (16 tools, from `search()` schemas + `core.py`)

- **Screenshots — primary channel.** `take_screenshot(title_pattern=None,
  use_regex=False, threshold=10, scale_percent_for_ocr=None,
  save_to_downloads=False, use_wgc=False)` → MCP Image.
  Implementation (`core.py:509`): `pywinctl.getAllWindows()` → optional fuzzy
  title match → `mss` grab (`_mss_screenshot`, `core.py:176`:
  `sct.monitors[0]` for full screen, or a `(left, top, width, height)` region
  for a window) → PIL convert → save PNG into a fresh `tempfile.mkdtemp()` →
  `Image(filepath)` returned. There is **no frame stream, no sequence numbers,
  no latest-frame slot, no fps** — perception is pull-per-call, and the skill
  workflow is explicit about the consequence: "Screenshot first; never click
  blind. Re-screenshot after every navigation or dialog — coordinates from
  stale screenshots click the wrong thing."
- **OCR — the only structured perception.** `take_screenshot_with_ocr(...)`
  (`core.py:734`) runs global `RapidOCR()` (instantiated at import,
  `core.py:50`; `from rapidocr import RapidOCR`) over the captured image and
  returns a *string* of `(box_4_corners, text, confidence)` tuples. Its own
  docstring: *"Know that OCR takes around 20 seconds on an mid-spec pc at
  1080p resolution."* No image is returned to the model by this tool, so in
  practice the LLM still needs a screenshot to interpret layout — OCR is an
  add-on, not a replacement.
- **Window list.** `list_windows()` (`core.py:1077`): `pywinctl` titles
  (title-less windows filtered out) with `left/top/width/height/is_active/
  is_visible/is_minimized/is_maximized`. **No stable window ID, no PID, no app
  class** — titles are the only handle, matched fuzzily (`fuzzywuzzy`
  `partial_ratio`, `_find_matching_window`, `core.py:328`; screenshot default
  threshold is **10**, i.e. almost any best fuzzy match is accepted).
- **Screen size.** `get_screen_size()` → `{width, height}`.
- **No accessibility tree.** No AT-SPI/UIA/DOM anywhere: no `pyatspi`, no
  element refs, no roles/names. OCR boxes and raw pixels are all it has.

### 1.2 Step granularity

**The LLM is the loop; the server is stateless primitives.** One "step" =
one LLM turn containing a screenshot image + tool call(s), then the model
re-invokes itself. The skill prescribes the cadence (screenshot → act →
re-screenshot). There is no server-side retry, wait-for-change, or
verification: `execute_actions` (below) can run many actions from *one*
perceived state, but nothing re-perceives inside a batch.

Two perception side-effects worth noting because they make "read-only"
screenshot calls non-passive in window mode:

- Full-screen capture sleeps `time.sleep(0.15)` (`prepare_for_screenshot()`,
  to hide its own overlay indicator) before grabbing.
- **Window-targeted capture activates the window** (`window.activate()` +
  `pyautogui.sleep(0.5)`), grabs its region, then re-activates the previously
  active window (+0.2 s). Perception mutates focus — exactly what our
  `FrameProducer` never does.

## 2. Action: primitives, batching, safety

Backend is **PyAutoGUI on X11** (`DISPLAY=:0`, `computer-control-mcp==0.3.18`
pinned in `~/.config/opencode/opencode.json`, `uvx --python 3.11` because
3.14 lacks onnxruntime wheels). The skill itself notes Wayland is a dead end
("fall back to a user-present manual step") — we are well ahead here
(wlvirtual/ydotool/wtype, portal frames).

- **Coordinates:** absolute screen pixels from the last screenshot
  (skill: "coordinates are absolute screen pixels from the last screenshot").
  No normalization, no element refs, no screen-relative fuzziness. The model
  must know the resolution (`get_screen_size`, 1920×1080 here) and do the
  arithmetic itself.
- **Primitives:** `mouse_move` (smooth by default, `duration=0.25` s
  easeInOutQuad tween), `click_screen`, mouse down/up, `drag_mouse`
  (default 0.5 s), `press_keys` (single / sequence / nested combos),
  `type_text` (`pyautogui.typewrite`), `wait_milliseconds`,
  `activate_window` (fuzzy title), `get_screen_size`, `list_windows`.
- **Batching:** `execute_actions(actions, fail_fast=True, failsafe=None)`
  (`core.py:1207`) executes a typed list in one MCP call — `move`, `move_rel`,
  `curve` (point lists, `interval_ms` default 5), `click` (+button/clicks/
  interval), `double_click`, `right_click`, `mouse_down/up`, `drag`,
  `scroll` (vertical clicks only), `type` (+interval), `press`, `hotkey`,
  `key_down/up`, `wait`, `activate_window` — returning per-action
  success/results. Docstring is honest about the purpose: *"reducing
  round-trip latency"* for "fluid curves, multi-step macros, gestures".
- **Server-side safety:** essentially none beyond `pyautogui.FAILSAFE = True`
  (main entry, `core.py:1494` — slam mouse to a corner to abort), which a
  batch caller can explicitly override with `failsafe=False`. There is no
  confirmer, no blocked-pattern list, no per-action authorization: if the LLM
  emits `type_text` with a password, the server types it.
- **Skill-level safety (prompt text only):** hard stops — never type passwords/
  OTPs/API keys/payment details; stop and hand back on login/2FA prompts;
  never submit purchases/billing/destructive account actions without explicit
  user confirmation. Enforcement = LLM compliance. One genuinely nice detail:
  the overlay hint deliberately **hides typed text** (`_overlay_action_hint`:
  "without exposing typed text or key contents").
- **Takeover:** none. No pointer-drift detection; a human grabbing the mouse
  mid-batch does not stop `execute_actions` (fail-fast triggers only on
  exceptions). The Tk overlay indicator (`screen_overlay.py`, disabled on this
  machine via `COMPUTER_CONTROL_MCP_OVERLAY=0`) shows *that* the AI is acting,
  but offers no pause affordance.

## 3. Latency: measured here, and where the rest comes from

### 3.1 Measured read-only probes (this machine, warm server, 1920×1080)

| Tool call | Measured | Notes |
|---|---|---|
| `get_screen_size` | **11 ms** | trivial |
| `list_windows` (1st) | 230 ms | 9 windows visible |
| `list_windows` (2nd, warm) | **31 ms** | pywinctl enumeration |
| `take_screenshot` (full screen, 1st) | **431 ms** | mss grab + PIL + PNG save to tempdir + MCP image transfer |
| `take_screenshot` (full screen, 2nd) | **271 ms** | floor with warm caches; includes the 0.15 s overlay-hide sleep |
| `take_screenshot_with_ocr` | not run (by design) | upstream docstring: ~20 s @1080p mid-spec |
| Window-targeted screenshot | not run (mutates focus) | code-implied floor: 0.15 + 0.5 (activate) + 0.2 (restore) ≈ **0.85 s** of sleeps before grab/encode |

The overlay's `activity.finish(min_visible=0.7)` looks alarming but is
**asynchronous** (`screen_overlay.py:873`: computes a delay and queues a hide
command; does not block the tool thread) — verified in source, consistent
with the sub-0.7 s measured screenshots. The real blocking sleeps are the
0.15 s prepare and, in window mode, 0.5 s + 0.2 s focus sleeps.

### 3.2 Full-step anatomy (architecture-forced, not measured end-to-end)

Screenshot (~0.27–0.43 s) → **LLM vision turn** (image tokens in, reasoning,
tool-call out — seconds for a frontier/chat model; this is the same cost class
as our deepseek planner, and as the ChatGPT Computer Use reaction benchmark
cited in `docs/PARITY-AUDIT-2026-12-16.md`, ≈4,656 ms avg reaction) → action
tool call (~10–30 ms MCP round-trip by the `list_windows` proxy, plus the
action itself: smooth move defaults to 0.25 s, drag 0.5 s) → mandatory
re-screenshot. Even with a hypothetical zero-cost LLM, the floor is
≈0.55 s/step (0.27 screenshot + 0.25 smooth move + transport).

### 3.3 Explicit comparison with our measured numbers

| Path | Per-step cost | vs computer-use screenshot alone (0.27 s) |
|---|---|---|
| Reaction harness (local pipeline) | ~51 ms | screenshot alone is **5–8×** the whole pipeline |
| D1-Omni (`D1OmniProvider`) | ~0.2 s/step | screenshot alone **exceeds an entire D1 step** |
| Dexter gesture (`DexterProvider`) | ~0.65 s/call | screenshot alone is 40–65% of a Dexter call |
| deepseek chat planner | seconds/step | **same class** — computer-use adds a screenshot tax on top |
| computer-use OCR grounding | ~20 s (their docstring) | ~100× a D1 step, ~400× the reaction harness |
| computer-use full step | screenshot + LLM turn + act + re-screenshot = seconds | — |

Latency conclusion: computer-control's latency is dominated by (1) the LLM
round-trip it structurally requires every step, (2) a 0.27–0.43 s full-frame
capture+encode+transfer tax per perception, and (3) in OCR mode, a ~20 s
RapidOCR pass. `execute_actions` batching amortizes (1) *within* one perceived
state and (3) is irrelevant there — which is why its docstring sells batching
as latency reduction. It cannot fix the per-step LLM turn, and blind batches
from stale screenshots are the failure mode the skill itself warns about.

## 4. What to steal — accept/reject per candidate, prioritized

Ranked by expected parity gain ÷ implementation cost. "Our file" names the
exact code that would change.

### P1 — ACCEPT: window-list-driven focus + planner-visible `activate_window` ⭐ #1

- **Their version:** `list_windows` + title-fuzzy `activate_window` (30 ms warm).
- **Our state:** we already have most of the plumbing *inside* the backend —
  `X11InputBackend._visible_window_ids/_activate_window/_focus_new_window`
  (polls up to 60×0.5 s for a post-launch window; docstring records a real
  "Calc flow failed exactly this way" focus bug), `_expected_window` tracking
  and `_ensure_focus` before type/key (`input_backends.py:176–283`). What's
  missing is planner visibility: there is no `activate_window` Action kind,
  and providers never see which windows exist, are active, or are minimized.
- **Change:**
  - `openskydive/actions.py`: add `"activate_window"` to `KINDS`
    (args `{title}` or `{window_id}`); not added to `RISKY_KINDS`
    (`safety.py:20`), so it passes `SafetyGuard` as `ok` but still per-action
    authorized like everything else.
  - `openskydive/input_backends.py`: `X11InputBackend.list_windows()` —
    `xdotool search --onlyvisible` (have it) + per-id `getwindowname`/
    `getwindowgeometry`/`getactivewindow` (IDs are stable, better than their
    title-only handles); `SyntheticInputBackend.list_windows()` for tests;
    `WaylandInputBackend` — reuse the sway-tree walk already in `_sway_drag`
    (`input_backends.py:361`) or return `[]` where unsupported.
  - `openskydive/input_backends.py` `ActionExecutor.execute`: one branch.
  - `openskydive/session.py` `AgentSession.run_instruction`: fetch the list
    lazily (on `open_app`, on takeover-drift at `_takeover_detected`, or when
    an instruction names a window/app) rather than per step; inject via
    `seen`/history context.
  - `openskydive/providers.py`: `_windows_context(...)` beside
    `_dims_context` (line 225), allowed-kinds list in `_PLAN_SYSTEM` (line
    201), so the planned-hybrid planner can emit `activate_window` first and
    then ground clicks with Dexter on a correctly-focused frame.
- **Impact:** parity gain = eliminates the obscured/minimized/wrong-focus
  click class (each failure currently costs a wasted Dexter call 0.65 s or a
  deepseek replan, seconds). Latency cost ≈ +30–100straight ms only on steps
  that fetch (warm MCP `list_windows` measured 31 ms; our per-window xdotool
  calls similar order for ~9 windows) — net-negative latency whenever focus
  is wrong, neutral otherwise. Cheapest item on this list because the
  activate/poll machinery already exists and is live-proven.

### P2 — ACCEPT (concept, not their implementation): passive crop/zoom grounding

- **Their version:** window-region screenshot — but it *activates* the window
  (+0.85 s sleeps, focus theft). We must not copy that mechanism.
- **Our better version:** crop the already-captured `Frame` (zero extra
  capture, zero focus change) and send the crop at native resolution to
  Dexter/D1 instead of the whole 1920×1080 downscaled to ≤960 px. We already
  know downscaling loses small targets (BENCHMARKS: D1 icon-click
  `executed=[]`, present-gate judged absent at ≤960 px; `_downscaled_png`
  docstring: full-HD was "seconds-scale" for chat models).
- **Change:** `openskydive/frames.py` — `crop_frame(frame, box)` (raw-pixel
  path trivial; encoded/tool frames need the PIL path providers already use
  lazily in `DexterProvider._frame_image`); `openskydive/providers.py` —
  generalize `_scale_actions` (line 58) to an affine unmap (scale **+**
  offset), and in `PlannedHybridProvider._plan_routed` (line 1040) add a
  crop-retry: when Dexter grounding fails/returns empty or D1's present-gate
  (<0.5, `D1OmniProvider._actions_from_answers` line 1439 area) rejects,
  re-ground on a ~480 px crop around the planned point and map back.
- **Impact:** parity gain high for small icons/text at 1080p (the exact case
  D1 currently gives up on). Latency: +1 Dexter call (0.65 s) or +1 D1 call
  (0.2 s) **only on the retry path**; hot path unchanged. Cost: medium —
  coordinate-transform correctness must be unit-tested on synthetic frames
  (offset bugs are silent click-misses). Ranked below P1 on cost, above it
  on raw parity-per-step.

### P3 — ACCEPT narrowly / REJECT as hot path: OCR grounding as Dexter fallback

- **Their version:** RapidOCR full-frame, ~20 s @1080p (docstring), boxes
  returned as an unparsed string. **Also buggy:** the docstring promises
  "adding the window offset … so clicking is on-point", but the code returns
  raw resized-image boxes (`zipped_results` → `str(item)` join) with **no
  window-offset addition and no scale-back** when `scale_percent_for_ocr < 100`.
  Copying their code copies wrong coordinates.
- **Our call:** reject full-frame OCR outright (20 s = 30× Dexter, blows any
  per-step budget; `session.py` plan timeout would eat it). Accept only a
  tertiary, off-by-default fallback in `PlannedHybridProvider._plan_routed`:
  when Dexter *raises/returns empty* (today's fallback is blind planned
  coordinates, line 1071–1073) **and** the step has a text target, OCR a
  region crop around the planned coordinates, fuzzy-match the target text
  (stdlib `difflib` — no fuzzywuzzy dep needed), threshold on confidence,
  click box center with correct crop-offset + scale transform. New
  `OcrGrounder` in `openskydive/providers.py`, gated by env/config.
- **Cost/parity:** cost medium-high (new dep: `rapidocr-onnxruntime` needs the
  same Python-3.11 pin dance their skill documents; neither `rapidocr` nor
  `tesseract` is present in system Python today — checked). Parity gain real
  but narrow: text-labeled targets Dexter misses. Even cropped, expect
  seconds-class latency, so it must never sit on the hot path. If P2's crop
  retry lands first, revisit whether OCR is still needed at all.

### P4 — DEFER: accessibility-tree element targeting

- **Their version:** does not exist (no AT-SPI/UIA/DOM; see §1.1). There is
  nothing to steal — this would be net-new work, not a transfer.
- **Our assessment:** `pyatspi` imports in system Python (checked), so a
  prototype is feasible: new `openskydive/atspi.py` enumerating the active
  window's elements (name/role/rect) as *planner context text* beside the
  frame, Dexter/D1 still grounding pixels. But coverage is uneven (Electron/
  canvas apps expose poor trees, LibreOffice partial, Wayland/portal
  restrictions), and element *activation* (vs coords) adds a second actuation
  semantics to `ActionExecutor`. Defer until P1/P2 land; revisit as a context
  hint, never as primary grounding.

### P5 — REJECT copying (already have it, better): action batching

`execute_actions` batching is the server compensating for its own LLM-loop
round-trips. We already have the equivalent where it belongs:
`SessionConfig.execute_chunk` + provider auto-enable (Dexter `execute_chunk =
True`, `providers.py:541`) drives the `pending` deque in
`run_instruction` (`session.py:573,598–606`), while `PlannedHybridProvider`
deliberately sets `execute_chunk = False` because per-step grounding needs
fresh frames. Stealing their batch shape would regress that deliberate split.
Only micro-idea worth noting: their per-action `results[]` reporting — our
chunk executions already emit per-action `executed` events with risk scores
(`session.py:652–658`), so nothing to take.

### P6 — REJECT: coordinate normalization à la computer-control

Their scheme (absolute pixels of the last screenshot, LLM does resolution
arithmetic) is a known error source we already fixed from the other side:
`_clamp_coords` (`session.py:69`), `_scale_actions`/`_dims_context`
(`providers.py:58,225` — added after live deepseek returned x=1600+ on an
800 px image), and D1's internal normalized 3×3 grid
(`_D1_GRID_ROWS/COLS` → cell centers, `providers.py:1439ff`). Actions stay
absolute-int in original frame space (`actions.py:21–30` validates); changing
the planner-facing space now would re-open the double-scaling bug class.
Nothing to steal.

### P7 — REJECT copying (we are ahead): user-takeover handling

They have none (§2). We have pointer-drift takeover detection (>8 px vs
expected pointer, or backend `user_moved`), `paused-by-user` state,
user-wins semantics, EscEsc stop, and mid-plan steer abandonment
(`session.py:90,237,245,280`). Their pyautogui corner-FAILSAFE is a
poor-man's stop with no resume semantics — and their batch `failsafe=False`
override actively removes it. Copy nothing; if anything, our takeover pause
is a feature *they* should steal.

### P8 — REJECT prompt-only confirmation; ACCEPT two micro-steals

Their safety rules live only in skill prose (never passwords/OTP/payments;
ask before purchases/destructive actions; hand back on login/2FA). The server
will happily type credentials. Ours is structural: `SafetyGuard.authorize`
runs before every executor call, risky kinds (`delete_file`, `send_message`)
deny unless a confirmer approves, blocked patterns hard-stop, and
`score()`/`ml_risk()` observability rides along (`safety.py:321–447`,
`session.py:613,652`). Keep that. Two zero-cost steals from their text/design:

1. Extend `_SYSTEM`/`_PLAN_SYSTEM` (`providers.py:180,201`) with their
   explicit stop-and-hand-back list (login/2FA prompt visible → stop;
   purchases/billing → confirm first). Ours currently says only "Never ask
   for passwords or credentials."
2. Mask typed text in user-facing announcements, as their overlay hint does —
   our `announce_actions` speaks `action.describe()` including
   `text='...'` (`session.py:677`, `actions.py:39`). Redact `type` text in
   the overlay/speech path (keep it in internal events).

## 5. What we must NOT copy (and why)

1. **LLM-as-loop per step.** Screenshot→LLM→one action→screenshot is
   seconds-per-step by construction and pays full-frame image tokens every
   step. It forfeits the entire D1 (0.2 s) / Dexter (0.65 s) / planned-hybrid
   latency architecture — the thing that puts us in Skydive's reaction class
   (178–278 ms in the parity audit) rather than ChatGPT Computer Use's
   (~4,656 ms). This is the central anti-pattern of the review.
2. **Full-screen screenshot per perception.** Measured 271–431 ms here for
   capture+encode+save+transfer, plus a fresh tempdir per call. Our
   producer-thread `LatestFrameBuffer` makes capture free at decision time.
3. **Full-frame RapidOCR on the hot path.** ~20 s per their own docstring;
   100× a D1 step. Region-cropped, gated, tertiary use only (P3).
4. **Perception that mutates the desktop.** Window screenshots that activate
   focus (+0.5 s sleep, +0.2 s restore) race the user and any other agent
   sharing the display — their own workflow warns "one GUI job at a time".
   Frames must stay passive.
5. **Absolute-pixel coordinates from stale screenshots + fuzzy title handles
   at threshold 10.** Silent mis-clicks when the model misjudges scale or
   the best fuzzy window match is wrong. Our scale-back transforms, clamps,
   and ID-based focus tracking exist precisely because of live failures here.
6. **Prompt-only safety and closable failsafes.** A server that types
   anything the LLM emits, with an override to disable its only abort, is a
   regression from `SafetyGuard` deny-by-default — full stop.
7. **PyAutoGUI/X11-only actuation.** Would throw away Wayland
   (ydotool/wtype/wlvirtual) and portal support. Their skill already concedes
   Wayland is out of scope.
8. **Their OCR coordinate code.** Docstring promises window-offset-adjusted
   absolute boxes; the code adds neither offset nor scale-back. Brittle
   *and* wrong — if OCR lands (P3), write the transform fresh and test it.
9. **Hardcoded sleeps as synchronization.** 0.15 s overlay hide, 0.5 s focus
   settle, 0.2 s restore — replaced in our world by frame-sequence waits
   (`get_newer_than`, `session.py:706ff`) that return as soon as the feed
   advances.

## Evidence index

- Skill: `computer-use` (loaded via skill tool), base
  `/home/vipul/.config/opencode/skills/computer-use`; backend config in
  `~/.config/opencode/opencode.json` (`computer-control-mcp==0.3.18`,
  `uvx --python 3.11`, `DISPLAY=:0`, overlay off, screenshots dir env).
- Schemas: Code Mode `search({namespace: "computer-control"})` — 16 tools,
  incl. `take_screenshot_with_ocr` (~20 s docstring) and `execute_actions`.
- Source: `~/.cache/uv/archive-v0/…/computer_control_mcp/core.py`
  (`take_screenshot:509`, `take_screenshot_with_ocr:734`, `list_windows:1077`,
  `execute_actions:1207`, `_find_matching_window:328`, `_mss_screenshot:176`,
  global `RapidOCR:50`) and `screen_overlay.py` (`AIActivity.finish:873`).
- Measured 2026-12-16 on `DISPLAY :0`, 1920×1080: `list_windows` 230 ms cold /
  31 ms warm (9 windows), `get_screen_size` 11 ms, full-screen screenshot
  431 ms / 271 ms. OCR and window-screenshot deliberately not run (display
  shared with another worker; both are expensive/mutating by construction —
  see §3.1 code-implied floors).
- Ours, cited inline: `openskydive/session.py`, `providers.py`, `frames.py`,
  `input_backends.py`, `safety.py`, `actions.py`; `docs/BENCHMARKS.md`,
  `docs/PARITY-AUDIT-2026-12-16.md`.

*Caveat:* timings are single-machine, warm-server, one session; the
"seconds per LLM turn" figure is architectural (same class as our deepseek
planner and the parity audit's ChatGPT CU reaction number), not a
stopwatch measurement of a hosted model. The screenshot/OCR/window costs,
however, are measured or read directly from the installed source.
