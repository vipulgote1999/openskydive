# OpenSkydive parity audit vs OpenAI Skydive — 2026-12-16

Independent test-and-comparison audit (this session), done while a second
agent continues feature development on `main`. Every claim below was
re-verified against the code and by execution on this host; SPEC.md statuses
that could not be reproduced are marked **overstated**, not repeated.

## Sources compared

- OpenAI, “Meet Skydive”, <https://openai.com/index/meet-skydive/> — fetched
  in full today (text + HTML). Published behaviour used as the target.
- GPT-6.1 Terra system-card addendum / Skydive appendix,
  <https://deploymentsafety.openai.com/gpt-6-1-terra/skydive> (fetched;
  model-level safety detail, no new product behaviour beyond the launch page).
- Videos embedded on the launch page (identified from the page HTML):

  | # | Clip | Length | What it shows (evidence) |
  |---|------|--------|--------------------------|
  | V1 | “Skydive product demo” (Vimeo 1255049710) | 140 s | Voice dialog: calendar (“move the crit to tomorrow”), read a recipe → ingredient list → order online, start playlist; open email, prioritise, open Leah’s email, click link, show full map, 3D terrain, keep scrolling; overlay a chart on the elevation map; screenshot chart + attach to email to Leah; **“every time I snap my fingers, hit send”**; shader tool iteration (colour, rotate axes, 2×2 grid of spheres); 3-second **screen recording** attached to a reply to Kate; add OpenAI logo, make bigger. (Auto-captions + storyboard frames inspected.) |
  | V2 | Photoshop faster edit (Vimeo 1254654048) | 16 s | The layer-mask teaching example (SPEC F16): user says “Tell me how to mask…”; bubble “1. Quick Selection (W) is highlighted in the left toolbar. I’ll use it to select the sharp blossoms.” with an **arrow** to the toolbar item and a highlight circle; user types “change the background of the text to green” and the bubble + arrow turn green. (Frames inspected.) |
  | V3 | Skydive evaluation (Vimeo 1255220650) | 62 s | Reaction benchmark, 60 s runs: ChatGPT Computer Use **12.0 clicks/min, ~4,656 ms** avg reaction; Skydive Default **210 clicks/min, ~278 ms**; Fastest **322 clicks/min, ~178 ms**. (Frames inspected.) |
  | V4 | Steve and Danny (Vimeo 1255223692) | 246 s | Voice-only Premiere editing: playhead to 15:50 and cut; move cut to a new sequence; zoom; saturation to 130; exposure to 1; “go back” (undo); audio +2; export titled “I Love Me”. Precise numeric, app-semantic operations by voice. (Captions inspected.) |
  | V5 | Livestream replay (YouTube `suIHOhNhgao`) | — | Title confirmed via oEmbed (“Introducing Skydive in ChatGPT: Use your computer at the speed of thought”). Transcript not retrieved; treated as launch/marketing, no behaviour claims taken from it. |

- Photos on the launch page (inspected):
  - **Entry point**: ChatGPT sidebar, bottom-left, “Open Skydive” tooltip on
    the flower/play icon right of the profile.
  - **Dock**: Skydive app icon (blue flower + play glyph) enlarged in the
    macOS Dock.
  - **Filmstrip diagram**: previous computer use = request screenshot → send
    screenshot → action → new screenshot (strictly serial); Skydive = live
    video frames + live audio waveform stream continuously into the model
    while actions overlap.

## Headline verdict

**Not complete parity — and not close on the model-facing half.** The
*local harness* half (perceive → guard → act → re-perceive, overlay,
instant stop, user takeover, cursor speed, privacy) is genuinely
implemented and tested on Linux. The *model-facing* half that makes
Skydive Skydive — continuous video+audio token streaming into a frontier
model, conversational long-horizon multi-app work, 17×/26× speed, the
ChatGPT-app entry point — is either partial, provider-dependent, or absent.
SPEC.md’s F-matrix is mostly honest about this, with three overstatements
found (F1 wording, F10 “pause a few seconds”, F5 visual position) and two
real bugs found and fixed during this audit (below).

## Test evidence (this host, 2026-12-16)

| Check | Result |
|-------|--------|
| `python3 -m unittest discover -s tests` **before audit fixes** | **FAILED — 37 errors, 32 skipped** (of 195). Every error: `TypeError: 'Event' object is not callable` at `session.py:427 producer.join()`. |
| Root cause | `FrameProducer._stop` (a `threading.Event`) shadowed `threading.Thread._stop()`, the internal method `join()` calls. Minimal repro confirmed; sibling thread classes (`KeyWatcher`, `GlobalGrabWatcher`) correctly use `_halt`. |
| Fix | `ecc9e5f` rename to `_stop_event` in `frames.py`; `04932ca` regression test `test_producer_join_after_stop_does_not_raise`. |
| Full suite **after fix** | **Ran 196 tests — OK (skipped=32)** in ~21 s. All 32 skips are gated live-desktop tests (X11/Wayland/portal wrappers). |
| `python3 -m openskydive --demo` | **DEMO OK** (exit 0): text instruction → annotate/type loop, voice-mode instruction in same session, risky `send_message` denied, simulated takeover stops, Esc-Esc detector fires. (This crashed in the `finally` block before the fix.) |
| `python3 scripts/benchmark.py` | **ALL PASS**: frame grab median 0.011 ms (320×200 synthetic, cached background), fixture-HTTP plan median 5.9 ms (localhost mock server — not a real model), dexter-bridge (simulated) 21.3 ms; scripted tasks pass with step medians 20–141 ms (dominated by executor pacing delays, see F8). |
| Live X11 on this host (own `Xvfb :99`, 800×600) | After fix `125053d`: `xlib-xgetimage` in-process capture works — 800×600 PNG (1,476 B), grab median **5.47 ms**, and a full `AgentSession` perceive→act loop over the real X11 source executed (`type hello`, seq 0→1). **Before the fix this host failed**: plain `libX11.so` does not exist without `libx11-dev` (only `libX11.so.6`), so capture silently fell through to scrot/maim/import — none installed here — and raised `BackendUnavailable`. Same bug fixed in the global Esc grab (`c7f1340`, watcher starts/stops cleanly under Xvfb). |
| Behavioural probes (synthetic/mock, this audit) | F1 per-step perceived seqs strictly advance (`[0,12,13,14]`, 4 consumed / 15 produced — latest-only confirmed); F12 zero files written to the output dir by default; F2 text→voice switch in one session executes; F8 cursor-speed 4× quarters the pacing delay exactly; F9 simulated user move aborts with `stopped_by=takeover`, 0 executed; F10/F11 `rm -rf /`, `curl\|sh`, credential-assignment **blocked** (score 100), `send_message` **denied-risky** (70), plain click allowed (0); F6 “make the background blue and the text bigger” → `overlay_style bg='blue' font_size=18`; F7 Esc-Esc detector and `toggle()` both work. |

ResourceWarnings in the suite (unclosed files in a few tests) are cosmetic
test hygiene issues, not failures.

## F1–F17 revisited

| # | SPEC claim | Audit verdict | Evidence / discrepancy |
|---|------------|---------------|------------------------|
| F1 | Continuous live video feed to the model, including while actions run — **done** | **OVERSTATED** | Locally true: `FrameProducer` thread streams into a latest-only buffer; session re-perceives between steps (probe seqs `[0,12,13,14]`; `test_streaming_reperception_between_steps`). But the *model* never receives a continuous stream: `OpenAICompatibleProvider` sends **one PNG per plan call** (that is still screenshot→act→screenshot at API level — exactly the left half of OpenAI’s filmstrip), `RealtimeAudioProvider` **ignores frames** (“text/audio only”), and Dexter gets newest + one 200 ms-earlier frame per call. Default feed is 5 fps. No provider consumes frames *while* an action runs. |
| F2 | Type or speak, switch mid-session — done/partial | **Confirmed, with the stated limit** | Text always; voice via external STT/mic/stream commands (`voice.py`), switchable per instruction (`input_mode`), demo + probes pass. Realtime audio-token streaming exists only as the experimental `RealtimeAudioProvider` adapter (fake-transport tested; real endpoint unverified, needs key + URL). Skydive’s “voice goes straight into the model as audio tokens” is not the default path here. |
| F3 | Starts first step while user still describing — partial | **Confirmed as partial** | `--voice-stream` acts on verb+object partials (`is_actionable_partial`, `test_partial_acts_before_final_transcript` passes). Speculative action on ambiguous/incomplete requests: not implemented — matches SPEC. The V1 demo shows much richer interruption/steering (“keep scrolling”, “make it bigger” mid-task); see “not in matrix” below. |
| F4 | Sees screen, clicks/types/navigates — done (X11/Wayland) | **Confirmed on X11 here; Wayland not re-verifiable on this host** | This host has no sway/grim/wtype/foot/xterm/scrot/tkinter, so the gated Wayland suites skip (as recorded in BENCHMARKS.md from the dev host). X11 capture + session loop verified live here under Xvfb (above) — but only after the `libX11.so.6` fix; a stock Ubuntu without `libx11-dev` and without scrot/maim/import previously got “No X11 screenshot tool found”. GUI-app navigation quality depends entirely on the configured LLM’s vision; the default mock planner is keyword-only and cannot navigate real apps (see V1/V4 gap). |
| F5 | Overlay circles/annotations — done | **OVERSTATED (position)** | Annotations exist on every overlay backend and are event-recorded headless. But Skydive/V2 draw a circle + explanatory bubble + arrow **on the target element in the app**. Ours: Tk draws the oval on its own fixed 640×120 canvas at raw coordinates (off-canvas for most screen points, and the window is not a fullscreen transparent layer); layer-shell and notify overlays only render the text `◎ label (x, y)` — no circle at the coordinates at all. `TkOverlay.show_text` also `delete("all")`s the canvas, wiping prior annotations. Screenshot-change proofs are real but do not demonstrate position parity. |
| F6 | On-screen text; restyle colour/background by asking — done | **Confirmed** | `overlay_style` via instruction phrases and REPL `/overlay`, validated colours, clamped font size (probe + `test_overlay_voice`). V2’s restyle (“background of the text to green”) works the same way here. Voice-overlay parity is via transcript→mock-phrase parsing only. |
| F7 | Stop instantly: button / Esc-Esc / same shortcut — done | **Mostly confirmed; one leg is API-only** | Tk stop button wired to `session.stop`; focused-terminal Esc-Esc via `KeyWatcher`; unfocused Esc-Esc via root-window `XGrabKey` (`globalkey.py`, live-verified under Xvfb here incl. start/stop cleanliness). **But**: the third leg — “the same keyboard shortcut that started the session” — exists only as `AgentSession.toggle()`; there is no global start/stop shortcut watcher and no app icon/shortcut that launches a session in the first place (see entry-point gap). |
| F8 | Customisable cursor speed — done | **Confirmed** | `--cursor-speed` 0.1–10× / REPL `/speed`; executor pacing delays scale exactly (probe: 0.060 s → 0.015 s at 4×). Note this scales *sleep delays*, not pointer-motion trajectories; Skydive’s slow/fast is about visible cursor movement. Functionally equivalent for pacing, visually simpler. |
| F9 | User mouse move takes priority — done | **Confirmed** | Takeover monitor pauses/aborts (`test_user_takeover_pauses_and_aborts`, probe `stopped_by=takeover`, 0 executed). Detection is pointer-position polling per step, not an event stream. |
| F10 | Pauses a few seconds for review before sending/deleting — done | **OVERSTATED (mechanism differs)** | Ours never *pauses a few seconds*: risky kinds are denied by default, or confirmed via an immediate TTY prompt (`interactive_confirmer`), or allowed under `--auto-confirm-risky`. No timed review pause exists. Stricter/safer, but it is not Skydive’s “pause for a few seconds” UX, and a non-TTY run can never send/delete at all. |
| F11 | Real-time safety stack blocks before acting — done (local) | **Confirmed as a local rules+heuristics stack; not comparable to OpenAI’s** | Pre-action `authorize()` on every step incl. audio path; blocked patterns (100), risky kinds (70), shell-verb/credential/transfer heuristics; deterministic score + seed-trained naive-Bayes `ml=` recorded on type/key events. Probes confirm block/deny/allow behaviour. OpenAI’s stack is a frontier-model safeguard system evaluated in their system card; ours is regex+heuristics — directionally the same shape, categorically weaker. Also note: the guard checks the *action*, never generated *speech/text content* — Skydive checks “what it is about to say or do”. |
| F12 | Privacy: frames/mic never stored — done, stricter | **Confirmed** | Latest-frame in memory only; transient tool-capture temp files deleted; mic WAV deleted after STT; `--retain-frames` is the only opt-in (`session.py:312`); probe: output dir stays empty. Events JSON is text/timing only. Op
...[truncated 6578 chars]