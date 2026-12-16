# OpenSkydive specification — digital twin of OpenAI Skydive

Clean-room reimplementation notes. OpenSkydive is **not affiliated with,
endorsed by, or derived from proprietary code of OpenAI**. It is built from
OpenAI's *public* description of Skydive only, for Linux systems.

Primary source (fetched during research):

- OpenAI, “Meet Skydive”, <https://openai.com/index/meet-skydive/>
  (sections: *How Skydive works*, *A new era of computing*,
  *How we built this*, *A faster safety stack, built for Skydive*,
  *Limitations*, *Availability*, *Looking ahead*).

## REA evidence ledger

Per the REA skill (`reverse-engineer-anything`): REA is used when a claim
depends on a shipped binary/package or runtime evidence. Findings:

| # | Question | Type | Evidence | Status |
|---|----------|------|----------|--------|
| E1 | What is OpenAI Skydive? | Observed (public web) | openai.com/index/meet-skydive/: “a new interface for your computer that turns words into actions… access through the ChatGPT desktop app for macOS… see what's on your screen and click, type, and navigate” | Answered |
| E2 | Is there a shipped Linux/macOS artifact we may legally analyse with REA to recover behaviour? | Observed (negative, bounded) | Skydive ships inside the closed ChatGPT macOS app; no artifact was supplied, and none is publicly downloadable for analysis in this environment. REA binary routes (`open_binary`, Ghidra, etc.) therefore have no lawful target. | Unresolved — no artifact; do not bypass |
| E3 | Is `skydive-project/skydive` the same product? | Observed (GitHub API) | `skydive-project/skydive` = “open source real-time network topology and protocols analyzer” — a different, older product that shares the name. Not the target. | Answered: not target |
| E4 | Does an `OpenSkydive` already exist? | Observed (GitHub API) | `nafisfaysal/OpenSkydive` exists (unrelated, no description). This project is published as `vipulgote1999/openskydive` to avoid confusion. | Answered |
| E5 | Internal protocol, frame rate/resolution, latency, safety classifiers, exact shortcut keys | Unknown | Not published on the source page. Recorded as unknowns; OpenSkydive makes documented design choices instead of claiming parity here. | Unknown (explicit) |
| E6 | Speed/accuracy claims | Observed (vendor claim, not independently measured) | Page: response time 17× (Default) / 26× (Fastest) vs existing ChatGPT computer use; OSWorld 2.1 ≈2 min/task vs 11 min (≈5×), accuracy similar to GPT-6.1 Terra. OpenSkydive does **not** claim these numbers. | Observed claim only |
| E8 | Optional local manipulation model: Dexter-1 0.8B (Steelman Labs) | Observed (HF model card + repo) | Apache-2.0 VLA computer-use model (base Holo-3.1-0.8B/Qwen3.5-0.8B): perceives screen *video* (newest frame + 200 ms-earlier frame + cursor crop + mouse history), predicts move/hold/click/double/right/scroll gestures and done/impossible status; served via `Steelman-Labs/dexter` at `ws://127.0.0.1:8765/ws`; weights 4.43 GB, GPU-class serving. OpenSkydive integrates it as opt-in `--backend dexter` (gestures → Actions → safety guard → Linux input), tested via fake transport and live bridge-session loops on portal and X11 (move+click gesture chunks coalesced to the click); live inference not runnable on this ARM host. See `docs/DEXTER.md`. No weights/code bundled. | Answered — integrated as optional backend, live serve partial |
| E7 | Prior art: another open-source Skydive alternative already exists | Observed (repo + local test run) | `saadkamal/opensky` v0.7.0, MIT licence, Electron/JS, macOS/Windows/Linux; Linux input via xdotool (X11) / Hyprland tooling, text passed on stdin, argv-only process execution. Its linux/linux-controls/input-guard/control-guard node tests pass 28/28 here (Node 26, no install). See `docs/UPSTREAM.md`. OpenSkydive is an independent stdlib-Python implementation adopting the same *patterns* (no shell interpolation, stdin typing) with credit; the Electron tree is not vendored (97 MB, x64 AppImage build — cannot build on this ARM/Termux host). | Answered — evaluated, patterns adopted, credit given |

If a lawful Skydive artifact is ever supplied, the REA route is:
`open_binary` → inventory → focused decompilation, keeping observations,
inferences and unknowns separate, exactly as this ledger does for web
evidence.

## Parity matrix

Status key: **done** = implemented and tested in OpenSkydive ·
**partial** = implemented with documented limits ·
**not-done** = deliberately/out-of-scope or blocked by unknowns.

| # | Published Skydive behaviour (paraphrased) | Evidence type | OpenSkydive status |
|---|--------------------------------------------|---------------|--------------------|
| F1 | Continuous live video feed of the whole desktop to the model, *including while actions run* — replaces the screenshot→act→screenshot loop | Observed | **partial (local stream done; model-facing stream partial)**: producer thread streams frames continuously into a latest-only buffer; the session loop plans ONE step, executes it, waits for a newer frame (`get_newer_than`), and re-plans — per-step frame seqs strictly advance (`test_streaming_reperception_between_steps`). OpenAI-compatible planning sends a **sequence of the most recent perceived frames with timestamps** (`plan_stream`, passage-of-time context) rather than a single PNG; Dexter sends newest + 200 ms-earlier frames. Still **not** token-level live video into the model while an action executes (the launch filmstrip's design): each plan call is one request carrying recent frames. Default feed 5 fps (`--fps`). Corrected 2026-12-16 per `docs/PARITY-AUDIT-2026-12-16.md` (previous “done” wording overstated the model-facing half). |
| F2 | Instruction by typing **or** speaking; can switch between text and voice in the same session | Observed | **done** (text) / **partial** (voice): external-command STT including mic capture (recorder→transient WAV→STT→delete) and streaming partial transcripts (`--voice-stream`); `input_mode` switchable mid-session. Realtime audio-token streaming is available only through the experimental RealtimeAudioProvider adapter (fake-transport proven at provider, text-session, audio-session, chunk-source, CLI audio-stream history-aware level (audio-driven portal and X11 clicks live-verified); real endpoint unverified, needs API key). |
| F3 | Starts working on the first step while the user is still describing the full request | Observed | **partial**: with `--voice-stream`, each new verb+object partial executes one further step as it arrives (accumulating lookahead), then continues on the final transcript if it adds anything new (early action on an actionable partial is live-verified on portal and X11 desktop paths; the final transcript line is never consumed in that proof). Speculative action on ambiguous/incomplete requests beyond verb detection is **not-done**. Mid-task steering is implemented between steps (`queue_steer` / REPL type-ahead lines become steering; `steer` event + `result.steered`, per-segment step budget capped by `max_steers`), and planner history now carries conversational turns (`user:`/`agent:` summaries, in-memory only) alongside action descriptions (`test_mid_task_steering_changes_instruction_between_steps`, `test_conversation_history_carries_across_instructions`). Steering also preempts *during* an action: executor pacing polls (`ActionPreempted` after the backend action), frame waits poll in 20 ms chunks and break on steer/stop, and with `--provider-timeout-s` configured an in-flight plan thread is abandoned when a steer queues (`test_steer_preempts_executor_pacing_delay`, `test_steer_preempts_frame_wait`, `test_steer_abandons_inflight_plan_thread`). Limits: a synchronous (no-timeout) provider plan cannot be interrupted, an already-dispatched backend click/type cannot be recalled, and conversational memory is turn summaries — not Skydive's continuous audio-visual dialogue. |
| F4 | Sees the screen and clicks, types, navigates through desktop apps in real time | Observed | **done** on X11/synthetic (live-verified: a real xterm received typed commands via our X11 backend under Xvfb — proof-file test in `tests/test_live_x11.py`; capture returns real PNGs) / **done** on Wayland via grim capture + wtype virtual-keyboard typing (live-verified under headless sway: PNG capture and a typed command into foot — `tests/test_live_wayland.py`, incl. named-output `grim -o` via `OPENSKYDIVE_WAYLAND_OUTPUT`, tools built from source per `docs/BUILDING-TOOLS.md`); the ydotool path remains unproven (`/dev/uinput` permission-denied in Termux; pure-Python wlvirtual typing + virtual-pointer click/scroll (multi-output extent via wl_output names/modes) live-verified (drag grab not observed under headless sway with virtual devices (see ROADMAP loop-26); X11 xdotool drag live-verified under Xvfb+openbox with incremental steps, and Wayland backend drag falls back to sway IPC move (live-verified)) instead), and portal screencast capture is productized as PortalFrameSource (`--display-backend portal`): direct impl CreateSession+SelectSources+Start succeed against a source-built portal-wlr backend and frames stream continuously via a persistent gst pipewiresrc->pngenc->fdsink pipeline under WirePlumber linking (damage-driven delivery; full AgentSession perceive→act→perceive loops over PortalFrameSource are live-verified, including over a real-socket fixture HTTP provider) (stock frontend still denies on Android: AccessDenied opening /proc/<pid>/root; probe in scripts/portal_probe.py, evidence in docs/BENCHMARKS.md). Compositor security is never bypassed. See ADR-1. |
| F5 | Overlay graphics on top of the screen: circles/annotations showing where to click, simple visuals | Observed | **partial**: annotations exist on every backend (headless events; Tk oval at the target coordinates on a screen-sized canvas, caption text non-destructive; stop button). Tk overlay live-verified under Xvfb (screenshot changes after draw; stop-button callback fires; physical xdotool click unverified under Termux Xvfb, widget-invoke verified). Limits vs. the launch video (bubble + arrow anchored to the target, transparent over the app): Tk window is not transparent over the desktop, and the Wayland layer-shell/notify paths render annotation *text* (`◎ label (x, y)`) rather than a circle at the coordinates. Native Wayland layer-shell overlay via gtk-layer-shell live-verified under headless sway (screenshot changes on show_text; style via Gtk CSS), with notify-send daemon overlay as fallback (mako build on Termux blocked: no xproto/sd-bus-provider packages). Corrected 2026-12-16 per the parity audit. |
| F6 | Responds with on-screen text; user can ask to change its colour/background | Observed | **done**: on-screen text/spoken action announcements (`--announce`) plus user restyling by instruction/voice phrase (background/text colour/font size via `overlay_style` actions, REPL `/overlay`) — applied live on Tk, recorded on headless; colours validated (named or #rrggbb), font size clamped. |
| F7 | Stop immediately at any time: on-screen stop button, Esc twice, or the same shortcut that started the session | Observed | **done** (focused terminal + GUI), shortcut leg via same toggle watcher: Tk stop button wired to `session.stop`; `EscEscDetector` fed by the live `KeyWatcher` thread during CLI runs (TTY raw mode restored after; pipe-tested); `session.toggle()` API. Global unfocused Esc also works via a root-window XGrabKey (Sync+ReplayKeyboard; live-verified with an xterm focused). The same XGrabKey mechanism with Ctrl+Shift+O toggles the session (`start_toggle_watcher` in `globalkey.py`, `--toggle-shortcut`, scoped to CLI runs while an instruction executes); a desktop entry (`openskydive.desktop`) provides the launch icon. Passive XRecord recording was prototyped across all range variants and abandoned — it never delivered device events under Xvfb. |
| F8 | Customisable mouse-cursor speed (slow to follow, fast to execute) | Observed | **done**: `--cursor-speed` (0.1–10×, default 1.0), applied to every executed move/click. |
| F9 | User input has priority: moving the mouse interrupts/takes control at any moment | Observed | **done**: takeover monitor — unexpected real pointer movement pauses the agent until the user resumes it. |
| F10 | Pauses a few seconds for review before certain actions (sending a message, permanently deleting files, …) | Observed | **partial (different mechanism)**: risky actions are denied by default, confirmed via an immediate TTY prompt, or allowed only under explicit `--auto-confirm-risky`. There is no timed few-second review pause; non-TTY runs can never send/delete. Stricter than Skydive, but not the same UX. Corrected 2026-12-16 per the parity audit. |
| F11 | Faster safety stack checks what it is about to say/do in real time; can block the response/action before it happens | Observed | **done** (local rules+heuristics): pre-action guard blocks destructive/shell-weaponised/credential-assignment actions, and denies by default pending review: shell-verb typing, credential mentions, and URL/IP transfer actions (IP-literal transfers and credential+transfer combinations score 70; command substitution scores 60 and is denied pending review). Every executed action records its deterministic risk score in events/`--events-json`. A tiny seed-trained naive-Bayes text scorer (word + bigram + char-trigram/4-gram/5-gram/6-gram/7-gram/8-gram/9-gram/10-gram/14-gram features, expanded seed corpus (96 phrases/class), `ml_risk`) is recorded on type/key events; production ML classifiers are **not-done**. |
| F12 | Privacy: screen images/video and mic audio are never stored/retained; only (if flagged) a transcript, text screen summary and action record may be kept | Observed | **done, stricter**: frames/audio are never written by default (latest-frame in memory only, transient capture temp files deleted); transcript/action summaries kept only in-memory unless the user explicitly opts in with `--retain-frames`. |
| F13 | Speed tiers Default/Fastest drawing on existing ChatGPT/Codex usage limits (published hours/week per plan) | Observed | **partial (local analogue)**: `--tier default|fastest` presets frame rate (5/15 fps) and, for fastest, a tighter provider timeout — it does not change provider latency, which is the configured model's. Cumulative usage metering (`--usage-limit-s`, session `usage_report()`) counts seconds spent running instructions (acting + listening) and stops with `usage-limit` when the budget is exhausted — the local shape of Skydive drawing on plan allowances (Pro 100: 5 h/wk … Pro 500 Fastest: 2.7 h/wk), without any ChatGPT/Codex subscription metering. Per-plan timeout (`--provider-timeout-s`) and per-instruction budget (`--max-seconds`) also bound hangs. |
| F14 | 10×+ faster than existing computer use; 17×/26× response-time claims; OSWorld 2.1 ≈5× | Observed (claim) | **partial**: no GPT-6-class/OSWorld claim is made or reproduced; a local task+latency benchmark harness is included (`scripts/benchmark.py`, recorded output in `docs/BENCHMARKS.md` — synthetic frame grab ~0.1–0.2 ms median after the caching optimisation, scripted tasks all pass; opt-in `--live` real-X11 xterm tasks also pass under Xvfb; fixture-server HTTP plan latency and live portal and X11 session latency plus dexter bridge plan latency are measured locally; `--live-wayland` grim/wtype tasks pass under headless sway). A dot-reaction harness (`scripts/benchmark.py --reaction`, same units as OpenAI's eval video: median reaction ms + clicks/min against their 4656 ms/12, 278 ms/210, 178 ms/322 targets) measures the local perceive→plan→act pipeline with a zero-latency pixel-scan planner (median ~51 ms at cursor speed 1.0 on the audit host, dominated by executor pacing; ~6 ms at speed 10) — shape comparison only, **not** a model-latency or OSWorld result. |
| F15 | Availability at launch: ChatGPT desktop app on macOS (Pro outside EEA/UK/CH; Business Premium globally); Windows “soon” | Observed | **different by design**: OpenSkydive targets **Linux** (X11 first, Wayland best-effort). macOS/Windows are out of scope. |
| F16 | Example: teach layer masks — circle where the user should click | Observed (example) | **done** in spirit: provider can emit `annotate`+`overlay_text` actions; mock provider demonstrates “circle/highlight …”. |
| F17 | Limitation: still waits for apps/websites to respond; some apps rate-limit operation speed | Observed | **done** (documented): noted in README; agent loop tolerates slow apps via wait actions and frame-stream re-perception. |

## Linux feasibility (ADR-1)

- **X11** permits global capture (in-process libX11 `XGetImage` preferred (`OPENSKYDIVE_X11_SCREEN` selects the output), `scrot`/`maim`/`import` fallback) and synthetic
  input (`xdotool`) for the session owner. OpenSkydive probes for these
  tools and fails with a precise message when `DISPLAY`/tools are absent.
- **Wayland** intentionally blocks global input/capture. The lawful paths
  are `xdg-desktop-portal` Screencast/RemoteDesktop (interactive user
  consent) and compositor-provided tools (`grim` on wlroots;
  `ydotool`/`wtype` where the compositor permits). OpenSkydive probes and
  degrades to a clear error/fallback instead of bypassing compositor
  security. Full interactive portal consent dialogs are **partial**.
- **Headless/demo**: a synthetic desktop (generated frames + simulated
  pointer/keyboard) makes the whole loop testable with no display, no API
  key, and no network — this is also how CI runs.

## Architecture decisions (ADR-2)

- Python 3 ≥3.10, **standard library only** — builds from a clean clone on
  any Linux with Python, nothing to pre-download.
- Provider-agnostic planner: `MockProvider` (deterministic, offline) and
  `OpenAICompatibleProvider` (any OpenAI-compatible `/chat/completions`
  endpoint the user configures with their own key via environment;
  the last 10 executed-action descriptions are sent as prior
  assistant turns so multi-step HTTP planning is history-aware; the fallback chain (primary -> mock) is live-verified on portal and X11 paths with a dead primary endpoint).
- Frames are consumed latest-only and never retained by default (see F12).
- Safety before execution, always: block → confirm-risky → execute.
- Every behaviour above is covered by `unittest` tests runnable headless.

## Prior art

- **`saadkamal/opensky`** (MIT) — experimental open-source alternative to OpenAI Skydive for macOS/Windows/Linux, desktop control by voice or text. Evaluated as evidence E7; see `docs/UPSTREAM.md`. Users wanting a full Electron GUI today can build/download that project directly.

## Out of scope / non-goals

Matching GPT-6 inference speed or OSWorld scores; macOS/Windows builds;
using prebuilt Skydive binaries; claiming any OpenAI affiliation.
