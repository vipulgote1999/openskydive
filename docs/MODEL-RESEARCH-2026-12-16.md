# Deep Research: a small, millisecond-class model to rival OpenAI Skydive for OpenSkydive

Date: 2026-12-16 · Depth: Thorough (3 parallel angles: small omni models ·
small GUI/VLA models · latency/serving reality on 6 GB) · Host target:
RTX 3050 Laptop 6 GB (6144 MiB, measured `nvidia-smi`), x86_64 Linux.

## Research question

Which small open model could rival OpenAI Skydive inside OpenSkydive —
video + audio + text understood in one go, live/real-time, answering in
Dexter-class milliseconds, model size very small (Dexter-class)?
Accuracy is explicitly deprioritised (mistakes are OK for testing);
latency, size, modality fit and testability on 6 GB decide the ranking.

## Executive summary

**No single open model today satisfies the whole wish-list as usually
stated** ("≤3B, video+audio+text in one autoregressive model, <100 ms
frame-to-action, emits desktop actions, fits 6 GB"). That sentence mixes
five different clocks (codec frame time, inter-token time, perception fps
with the LLM gated off, cloud time-to-first-audio, frame-to-action time).
But one candidate matches the *literal* request — **LiquidAI/d1-Omni-2B**:
2.17B, takes text + pictures + video + audio clips in one forward pass and
returns typed answers (including object boxes) with no token generation,
vendor-timed at 5.8 ms/question on H100 and 12.4 ms with a 10 s audio
clip, 21–40 ms on Apple M5 Pro. It is the only architecture found whose
shape (one pass → decision, never spells tokens) is compatible with
Dexter-class cadence *and* native audio input. No RTX 3050 / CUDA
measurement exists for it yet — it is a measure-first pilot, not a proven
fit, and at default frame resolutions even stronger hardware measured
0.3–0.68 s/image (Radeon, llama.cpp), so token caps are the latency knob.

For pure desktop manipulation, **Dexter-1 0.8B remains the proven
millisecond baseline** (already integrated, live-measured here), and
**ShowUI-π 0.45B** is the closest architectural rival (single-pass
flow-matching drag-trajectory head) — usable for testing only, because
its HF repo publishes no licence. Every literal omni chat model
(Qwen2.5-Omni, MiniCPM-o, Qwen3-Omni, VITA, Freeze-Omni) is seconds-class
to first action and/or does not fit 6 GB; they are reference points, not
recommendations, under the millisecond hard filter.

## Key findings

1. **Verified — OpenAI Skydive (online, primary).** Closed GPT-6-family
   model in the ChatGPT macOS app (2026-12-14). Streams a live desktop
   video feed continuously *including while actions run*; voice enters as
   audio tokens; first step can start while the request is still being
   described. Published: 17× (Default) / 26× (Fastest) response time vs
   prior ChatGPT computer use; OSWorld 2.1 ≈2 min/task vs 11 min, accuracy
   similar to GPT-6.1 Terra. No ms figure and no model size are published.
   <https://openai.com/index/meet-skydive/>

2. **Verified — Dexter-1 0.8B takes video frames + text, NOT audio.**
   HF card input list per step: instruction, newest frame, frame from
   200 ms earlier, zoomed cursor crop, last 2 s of mouse states, 4 learned
   tokens. Outputs: status classifier (in progress/done/impossible),
   cursor position head, gesture head (move/hold/click/double/right/
   scroll); server expands each prediction to 4 mouse states 33 ms apart,
   "a new prediction comes about every 133 ms" (4090-class setup in the
   card). Apple silicon: 700 ms+/step. Local records here: ~300 ms/call
   server-side (torch fallback, RTX 3050), 436 ms median simulated bridge,
   ~510 ms/step session loop, 0.65–0.7 s/call closed-loop findings
   (`docs/DEXTER.md`, `docs/BENCHMARKS.md`, SPEC F14). So "acts in
   milliseconds" = hundreds of ms, fastest local manipulator available,
   but not 1–10 ms. Audio enters OpenSkydive separately (streaming
   STT→text, or the experimental cloud `realtime-audio` provider whose
   frame content is ignored) — never into Dexter.
   <https://huggingface.co/SteelmanLabs/Dexter-1-0.8B>

3. **New — d1-Omni-2B is the only found model matching the literal spec.**
   2.17B decision model (built on LFM3-Omni-2B): "returns calibrated
   answers in one forward pass, without generating tokens"; inputs are a
   text/JSON state, pictures, a video, audio clips and named questions
   (written *or spoken*); outputs are typed answers with probabilities,
   including text/number extraction, object boxes in pictures, and
   quantity estimates. Vendor warm timings (bf16, after `model.compile()`,
   median of 20): H100 5.8 ms/question, 12.4 ms with a 10 s audio clip,
   12.1 ms for a 384 px picture; Apple M5 Pro 21.1 ms / 33.3 ms / 40.2 ms.
   Licence: LFM Open License v1.0. Caveats: (i) no CUDA/3050 measurement
   published — independent Radeon llama.cpp GGUF measurement: text
   0.10–0.13 s, audio 0.19–0.21 s, still image 0.30–0.68 s, video clips
   2.3–3.0 s, memory 2.44–4.56 GiB by ubatch; (ii) box extraction is in
   the Transformers path — the GGUF path reportedly supports only
   yes/no·choice·score question types today; (iii) spoken *long* states
   lose accuracy (heard 22.8 vs written 42.0 on spoken-short-states rows),
   while spoken *questions* match written ones (44.7 vs 45.2).
   <https://huggingface.co/LiquidAI/d1-Omni-2B>

4. **New — ShowUI-π is Dexter's closest architectural rival.**
   450M params (HF API: 450,004,387 params, 900 MB BF16), built on
   SmolVLA/LeRobot, flow-matching head predicting drag-trajectory chunks
   (x, y, mouse down/up sequences; click = minimal drag) from a single
   screenshot + instruction, conditioned on streaming observations.
   ScreenDrag overall success 26.98%, ahead of Gemini-2.5-CUA (22.18) and
   OpenCUA-7B (21.98) on that benchmark. No latency published (single-pass
   chunk prediction suggests ms-class is plausible — must be benched),
   and **no licence is published** (no licence field, no LICENSE file) —
   internal testing only until clarified. No audio, no status/gesture
   typing, drag-domain training.
   <https://huggingface.co/showlab/ShowUI-pi>,
   <https://arxiv.org/abs/2512.24965>

5. **No small GUI/computer-use model accepts audio input.** Across
   Dexter/Holo, ShowUI-2B/π, OS-Atlas, UI-TARS, GUI-Owl, AgentCPM-GUI,
   Aguvis, Aria-UI, CogAgent, Ferret-UI Lite, InternVL3-GUI: all are
   screenshot(s)/frames + text in, actions out. Audio must enter as
   STT→text (protects the ms loop; VAD/endpointing belongs outside the
   manipulator) or via a general omni/decision model (d1-Omni, item 3).

6. **Every literal omni chat model fails the millisecond filter on 6 GB.**
   Qwen2.5-Omni-3B: no numeric latency published by Qwen; BF16 reference
   minimum 18.38 GB (15 s video, transformers); 6 GB path is community
   GGUF thinker-only; weights under a non-commercial research licence.
   MiniCPM-o 4.5 (9B, true full-duplex): *measured* TTFT 0.6 s on RTX 4090
   at 11 GB INT4 — already seconds-class and over budget on a 24 GB card;
   vendor minima 12 GB (llama.cpp-omni) / 28 GB (PyTorch demo).
   Qwen3-Omni-30B-A3B: "234 ms" is a theoretical first-packet figure under
   datacenter serving; measured RTX 4090 INT4 TTFT 1.0 s @ 20.3 GB; Q4
   file alone 18.6 GB. VITA-1.5: vendor claims 1.5 s interaction latency.
   Freeze-Omni: ~745 ms statistical / ~1.2 s real-world (7B, audio-only).
   Independent measurement of Qwen2.5-Omni-7B (BF16, Transformers, single
   H200): RTF 1.93×, ~13 s time-to-first-audio with sentence streaming.
   Moshi (7B, audio-only) is the fastest published open duplex clock —
   160 ms theoretical / 200 ms practical on an L4 — and still has no
   vision or actions. Gemini Live, the production cloud reference,
   ingests video at 1 fps / 768×768.

7. **Best small GUI agents are seconds-class text loops.** GUI-Owl-1.5-
   2B-Instruct (Qwen3-VL 2B, MIT): strongest 2B-class agent scores found
   (OSWorld-Verified 43.5, AndroidWorld 67.9) — but its published vLLM
   recipe is validated on a 96 GB A100 at 3,072,000 px longest edge, and
   it must spell `Thought:` + action tokens. UI-TARS-2B-SFT (Apache-2.0,
   GGUF exists) and Holo2-4B are comparable class. Independent vision
   TTFT anchor: Qwen2.5-VL-3B 4-bit on M5 Pro — encode 130 ms (MLX) /
   180 ms (llama.cpp) + prefill-dominated total 0.9–1.2 s for a two-
   sentence answer. On a 3050, expect first-action ≥ ~0.5–1 s for this
   class. Useful as planners/grounders outside the ms loop; they do not
   answer in Dexter-class milliseconds.

8. **Latency mechanisms that actually help (and don't).** Chunked prefill
   / continuous batching smooths a busy server but doesn't remove a single
   frame's encode+prefill. Speculative decoding speeds autoregressive
   decode only (irrelevant to single-pass heads). KV reuse / prefix
   caching can eliminate >99% of re-prefill for streaming video
   (StreamVLN) but KV grows ~5 GB per 2K tokens at 7B — on 6 GB use a
   sliding window / latest-frame-wins. Event gating (StreamMind) is how
   "100 fps" perception coexists with an LLM: the cheap gate runs every
   frame, the expensive model only on events. Frame-rate/resolution caps
   are the industry's real lever (Gemini Live 1 fps; Dexter's 2-frame +
   crop recipe).

## Prioritized test list (millisecond hard filter applied)

Latency classes: **(a)** Dexter-class cadence plausible/proven on ≤6 GB —
fresh prediction ~100–300 ms class · **(b)** several-hundred-ms ·
**(c)** seconds-class or does not fit 6 GB. "Inferred" = architecture-based
estimate, no published measurement on this hardware class.

| # | Model | Params | Inputs → outputs | Latency evidence | 6 GB fit | Licence | Verdict |
|---|-------|--------|------------------|------------------|----------|---------|---------|
| 1 | **LiquidAI/d1-Omni-2B** (pilot first) | 2.17B | text state + pictures + **video + audio clips** + spoken/written questions → typed answers w/ probabilities, object **boxes** | Vendor warm: 5.8 ms (H100), 12.4 ms w/ 10 s audio, 21–40 ms (M5 Pro). Independent Radeon GGUF: image 0.30–0.68 s, video 2.3–3.0 s. 3050: **(a) plausible only capped-token; unmeasured** | Transformers bf16 path; GGUF Q8_0 1.85 GB + mmproj reported | LFM Open v1.0 | **Only literal-spec match.** Pilot-measure on the 3050 before any integration |
| 2 | **Dexter-1 0.8B** (baseline, proven) | 0.8B | instruction + newest frame + 200 ms frame + cursor crop + mouse history + text → position + gesture heads + status | Vendor ~133 ms cadence (4090-class); **measured ~300 ms/call → ~510 ms/step → 0.65 s/call closed loop on RTX 3050** | ~2.3 GB VRAM measured; 4.43 GB fp32 weights | Apache-2.0 | **(a) proven.** Remains the ms manipulator; no audio |
| 3 | **ShowUI-π** (test-only) | 0.45B | single screenshot + instruction (+ streaming obs) → flow-matching drag-trajectory chunks | Not published → bench required; single-pass head suggests **(a)/(b) plausible** | 900 MB BF16 — easily fits | **Not published — do not ship** | Closest Dexter rival for drag/click; test-only |
| 4 | LiquidAI/LFM3-Omni-2B (fallback) | 2.17B | text+image+video+audio → text+speech (autoregressive) | RTX 3060 measured (llama.cpp, text): prefill 4157 tok/s, decode 137.7 tok/s, TTFT 136 ms → 3050 first-action **(b) inferred 400–800 ms capped** | GGUF Q4 pair ≈1.4 GB | LFM Open v1.0 | Best literal omni that fits; several-hundred-ms, short-output prompting only |
| 5 | GUI-Owl-1.5-2B-Instruct / UI-TARS-2B-SFT | 2B | screenshot(s) + instruction → text actions | Not published (ms); recipe validated on 96 GB A100; vision TTFT class ≈0.9–1.2 s on M5 Pro → **(c) on 3050 inferred** | BF16 ~4 GB weights (est.); 4-bit/GGUF needed at high res | MIT / Apache-2.0 | Strongest small GUI agents; planner/grounder role, not ms loop. No audio |
| — | Qwen2.5-Omni-3B, MiniCPM-o 2.6/4.5, Qwen3-Omni-30B-A3B, VITA-1.5, Freeze-Omni | 3B–35B | literal video+audio+text (±speech out) | **(c)** — see Key finding 6 (measured seconds / no-fit on 6 GB) | No compliant 6 GB path at ms class | Qwen-Omni: non-commercial research licence (blocker) | Reference only; fails ms + fit |

Honourable mentions checked and excluded on size/availability: Holo2-4B /
Holo-3.1-4B (better accuracy, >6 GB BF16, text loop), Ferret-UI Lite 3B
(best 3B grounding numbers found, arXiv-only — no weights located),
Aria-UI (25B total despite "3.9B activated"), CogAgent-18B,
AgentCPM-GUI-8B (smartphone-trained), Holo4-27B/35B-A3B (far over
budget). Steelman Labs teased a larger 4B Dexter successor on their blog;
nothing released as of 2026-12-16. A secondary quantized Dexter build
reports 82.3 ms warm end-to-end on Apple M5 Max (MXFP8) — not CUDA.

## Recommended test order on this host (each step gated on measured ms)

1. **Bench d1-Omni-2B on the RTX 3050 (decision pilot, ~1 day).**
   Transformers bf16 path (`model.system_one`, trust_remote_code) with
   hard token caps: ≤384–768 px frame, ≤~512–1024 vision tokens/frame,
   ≤2 s audio clip, short text state. Questions to pilot:
   (i) box extraction — "locate the Apply button" → click centre;
   (ii) choice questions discretising gestures (click/move/scroll at a
   named target); (iii) spoken instruction clip in the `instructions`
   audio field. Record warm p50/p95 ms (exclude ~1 min compile warmup).
   **Gate: median fresh-answer ≤300 ms to continue; >1 s at capped
   tokens = fails the hard filter, demote to tier 2.**
2. **Bench ShowUI-π via LeRobot on CUDA (manipulator rival).** Measure
   chunk-inference ms on 1080p frames vs Dexter's ~300 ms/call; test
   click-as-minimal-drag on real X11. Licence check with authors before
   anything beyond local testing.
3. **Keep Dexter-1 as the production ms manipulator** in the existing
   hybrid (`--backend planned`: planner outside the cadence, Dexter
   re-grounds per fresh frame). Voice stays streaming-STT→text (SPEC F2/F3,
   already live-verified on partials) — this protects the cadence;
   revisit only if step 1 proves native-audio decisions are ≥ as fast.
4. **Optional:** LFM3-Omni-2B GGUF Q4 with ≤20-token action outputs as a
   single-model video+audio+text experiment, accepting (b)-class
   400–800 ms. GUI-Owl-2B/UI-TARS-2B only as quantized planner/grounder
   candidates if planner quality (not ms) becomes the bottleneck.

## Contrarian views and risks

- **Vendor ms numbers are not 3050 numbers.** d1-Omni's 5.8 ms is H100
  bf16 warm after compile; the only independent consumer measurement
  (Radeon, ~4× the 3050's memory bandwidth) already lands at
  0.30–0.68 s/image and seconds for video. Every "(a) plausible" above is
  inference until measured on this card. Dexter's vendor 133 ms likewise
  became 300–700 ms here.
- **"Single model, everything in" may be the wrong unit of decomposition.**
  Skydive's in-model audio works because the model is GPT-6-class cloud
  infrastructure with unpublished latency. For an *action* loop the
  published evidence consistently favours: streaming front-end
  (VAD/STT or audio clips) → planner outside the cadence → single-pass
  manipulator. d1-Omni is interesting precisely because it collapses the
  first two into one pass without autoregressive decode — but it emits
  decisions/boxes, not gestures; turning boxes into reliable drags,
  typing and scrolling still needs adapter logic or fine-tuning.
- **Licence traps:** ShowUI-π publishes no licence (test-only);
  Qwen2.5-Omni weights are non-commercial; LFM models carry the LFM Open
  v1.0 terms (commercial revenue cap) — fine for this project's testing,
  check before any distribution decision.
- **Dexter benchmark attribution:** HardBench 92.1% / ComponentBench
  98.9% are *system* results with gpt-6.2-sol as planner (card-explicit),
  not Dexter-alone scores; do not compare them with ScreenSpot/OSWorld
  grounding numbers for text-agent models.
- **Serving recipes assume big GPUs.** GUI-Owl-1.5-2B's validated recipe
  (A100 96 GB, 3M-pixel frames, 32K context) and ShowUI-2B demo reports
  (~10 GB VRAM in community discussion) warn that nominal 2B weights do
  not imply a 6 GB live loop at desktop resolutions.

## Open questions

- Measured warm latency of d1-Omni-2B (Transformers bf16 and GGUF) and
  ShowUI-π on an RTX 3050 6 GB at capped tokens — the single most
  decision-relevant missing numbers; no public source has them.
- d1-Omni box-extraction accuracy on real desktop UIs (its benchmarks are
  decision/vision suites, not GUI grounding suites); does GGUF gain box
  support, or is Transformers bf16 the only path?
- ShowUI-π licence (author clarification) and its behaviour beyond drag
  domains (typing/scrolling/status).
- Steelman Labs' teased 4B Dexter successor: release timing, size,
  latency class.
- Whether a fine-tuned d1-style decision head (boxes → gestures) can be
  trained on OSWorld-style data within this project's means — out of
  scope for testing-first, noted for roadmap.

## Sources

Primary (vendor cards/repos/papers) first; latency clocks and hardware
are stated per source — rows are not directly comparable.

- OpenAI, "Meet Skydive" (2026-12-14) — live video + audio-token stream,
  17×/26× response, OSWorld 2.1 ≈2 vs 11 min; no ms published.
  <https://openai.com/index/meet-skydive/>
- Steelman Labs, Dexter-1-0.8B HF card — inputs/outputs, ~133 ms cadence
  (4090-class), 700 ms+ Apple silicon, Apache-2.0.
  <https://huggingface.co/SteelmanLabs/Dexter-1-0.8B>
- Steelman Labs, Dexter release blog + GitHub repo — frame-stream
  contract, limitations, teased 4B successor (unreleased at search date).
  <https://steelmanlabs.com/blog/dexter-1-08b> ·
  <https://github.com/Steelman-Labs/dexter>
- Liquid AI, d1-Omni-2B HF card — single-pass text/picture/video/audio
  decisions, boxes, warm speed table (H100/MI325X/M5 Pro), LFM Open v1.0.
  <https://huggingface.co/LiquidAI/d1-Omni-2B>
- Liquid AI, d1-Omni-2B-GGUF repo (via research angle) — GGUF Q8_0 1.85 GB
  + mmproj; question-type limits (boxes not yet in GGUF path).
  <https://huggingface.co/LiquidAI/d1-Omni-2B-GGUF>
- Independent d1-Omni-2B measurement on Radeon/Mac (llama.cpp GGUF) —
  text 0.10–0.13 s, audio 0.19–0.21 s, image 0.30–0.68 s, video 2.3–3.0 s,
  2.44–4.56 GiB. <https://abn.is/void/reports/d1-omni-2b-on-four-gpus>
- llm-bench, LFM3-Omni-2B Q8_0/BF16 on RTX 3060 12 GB (llama.cpp, text) —
  prefill 4157 tok/s, decode 137.7 tok/s, TTFT 136 ms.
  <https://llm-bench.io/benchmarks/cmvze657i02um01la3h3v4q8e>
- ShowAI/showlab, ShowUI-π HF card + API — 450M SmolVLA flow-matching
  drag model; no licence field. <https://huggingface.co/showlab/ShowUI-pi>
- ShowUI-π paper (arXiv:2512.24965) + project page — ScreenDrag 26.98%.
  <https://arxiv.org/abs/2512.24965> · <https://showlab.github.io/showui-pi/>
- H Company, Holo-3.1-0.8B / Holo2-4B HF cards — Dexter's base family,
  Apache-2.0, text/function-call actions; Holo2-4B OSWorld 37.7%.
  <https://huggingface.co/Hcompany/Holo-3.1-0.8B> ·
  <https://huggingface.co/Hcompany/Holo2-4B>
- mPLUG, GUI-Owl-1.5-2B-Instruct HF card — Qwen3-VL 2B, MIT,
  OSWorld-Verified 43.5; vLLM recipe validated on A100 96 GB.
  <https://huggingface.co/mPLUG/GUI-Owl-1.5-2B-Instruct>
- ByteDance Seed, UI-TARS-2B-SFT / UI-TARS-1.5-7B HF cards — text
  Thought/Action loops, Apache-2.0. <https://huggingface.co/ByteDance-Seed/UI-TARS-2B-SFT>
- Qwen, Qwen2.5-Omni technical report (arXiv:2503.20215) + GitHub memory
  table — streaming mechanisms, no ms table; BF16 min 18.38 GB (15 s video).
  <https://arxiv.org/abs/2503.20215> · <https://github.com/QwenLM/Qwen2.5-Omni>
- OpenBMB, MiniCPM-o-2_6 HF card + MiniCPM-V GitHub (o 4.5 release notes) —
  8B/9B live-streaming omni; no ms latency published.
  <https://huggingface.co/openbmb/MiniCPM-o-2_6> · <https://github.com/OpenBMB/MiniCPM-V>
- Independent streaming-voice tutorial/measurement (arXiv:2603.05413) —
  Qwen2.5-Omni-7B BF16 on H200: RTF 1.93×, ~13 s TTFA; Qwen3-Omni Thinker
  vLLM on H200: 48 ms TTFT text-only. <https://arxiv.org/html/2603.05413>
- Freeze-Omni paper (arXiv:2411.00774) — 745 ms statistical / ~1.2 s
  real-world, 7B audio-only. <https://arxiv.org/html/2411.00774v5>
- Kyutai, Moshi GitHub/HF — 7B duplex audio, 200 ms practical on L4.
  <https://github.com/kyutai-labs/moshi>
- StreamMind (arXiv:2503.06220) — 100 fps perception on A100 with
  event-gated LLM invocation. <https://arxiv.org/html/2503.06220v3>
- StreamVLN (arXiv:2507.05240) — 7B on RTX 4090, 0.27 s/4 nav actions;
  ~5 GB KV per 2K tokens warning. <https://arxiv.org/html/2507.05240v1>
- Google, Gemini Live API capabilities docs — video at 1 fps, 768×768
  recommended; no ms published. <https://ai.google.dev/gemini-api/docs/live-api/capabilities>
- OpenAI, GPT-4o system card — audio response 232 ms min / 320 ms avg
  (voice only, not Skydive actions). <https://openai.com/index/gpt-4o-system-card/>
- Local records: `docs/DEXTER.md` (live RTX 3050 serve, ~300 ms/call,
  ~2.3 GB VRAM), `docs/BENCHMARKS.md` (436 ms bridge median, ~510 ms/step,
  0.65–0.7 s/call closed loop), SPEC F1–F3/F14. In this repo.

## Rerun Inputs

```
workflow: firecrawl-deep-research
topic: Small millisecond-class open model rivalling OpenAI Skydive for OpenSkydive — video+audio+text in one go, Dexter-class size/latency, fits RTX 3050 6GB; accuracy deprioritised
depth: thorough (3 parallel angles, SearXNG-first, primary sources)
output: markdown (this file) + prioritized chat summary
hard filter added mid-research by user: fresh prediction every ~100-300ms (Dexter-class), seconds-class = non-compliant
```

Follow-up to the pilots above: record results in `docs/BENCHMARKS.md`
(same latency units as the Dexter rows) and update SPEC evidence if a
pilot graduates to an integrated backend.
