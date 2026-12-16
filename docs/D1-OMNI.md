# Optional local backend: d1-Omni-2B quantized (Liquid AI, via llama.cpp)

Research basis: `docs/MODEL-RESEARCH-2026-12-16.md` (evidence E9 in
`SPEC.md`). Status: **measured pilot on this host 2026-12-16** (numbers
below) — opt-in backend, synthetic closed-loop verified; real-desktop
and live-microphone runs are the remaining proof steps.

## What it is

LiquidAI **d1-Omni-2B** (2.17B, LFM Open License v1.0) is a *decision*
model built on LFM3-Omni-2B: text state + pictures + video + audio clips
in, typed answers (yes/no `noul`, `choice`, `score`, with
probabilities) out, **one forward pass, no token generation**. That
single-pass shape is the only architecture found that can plausibly
answer in Dexter-class milliseconds while accepting audio natively —
but each call is a stateless batch decision over uploaded media, **not**
a continuous Skydive-style streaming session (no watch-while-acting, no
audio tokens). OpenSkydive feeds it frame-by-frame via its normal
perceive → act → re-perceive loop (`plan_stream` = latest frame wins).

GGUF support in llama.cpp (≥ b11960): `noul`/`choice`/`score` only —
**boxes/extraction are not supported yet** in the GGUF path. OpenSkydive
therefore discretises the screen into a 3×3 grid choice question and
clicks the chosen cell centre (precision ≈ ⅓ screen; mistakes expected
and acceptable for testing). A `done` noul question stops the loop.

## Serve the quantized model (pre-quantized, low VRAM)

Official LiquidAI GGUF ships only BF16/F16/Q8_0. The pilot uses the
community **Paretrix Compact-33pc** pre-quantized build (imatrix hybrid
quantization of the official BF16, same LFM licence; publisher-reported
96.5% identical answers to BF16 on JevBench, ~47 ms p50 text on RTX 4060):

- Model: <https://huggingface.co/Soulfate24/d1-Omni-2B-Paretrix-GGUF>
  (`model-Paretrix-Compact-33pc.gguf`, 1,114 MiB) +
  `mmproj-Paretrix-Balanced.gguf` (351 MiB, vision+audio projector).
  Smaller rungs (Nano/Pico/Femto, 738–927 MiB) and larger rungs
  (Precision/Fidelity) live in the same repo.
- Runtime: llama.cpp ≥ b11960 (prebuilt Vulkan or CUDA release, or a
  local build). Serve:

```bash
llama-server -m model-Paretrix-Compact-33pc.gguf \
  --mmproj mmproj-Paretrix-Balanced.gguf \
  --host 127.0.0.1 --port 18080 \
  -b 1024 -ub 512 -c 2048 --n-gpu-layers 99
```

`-ub` caps the batch token budget per call; the whole prompt
(vision tokens + state + questions) must fit in one physical batch,
so keep question text short (the provider does) — measured working
config on this host is `-b 1024 -ub 512` (≤256 vision tokens/frame),
which also leaves VRAM headroom to co-reside with the Dexter server
(`-ub 1024` failed Vulkan allocation with Dexter loaded). Raise
`-ub` only with VRAM to spare; lower `--n-gpu-layers` if still tight.

## Use from OpenSkydive

```bash
python3 -m openskydive --backend d1-omni --instruction "click the red button"
OPENSKYDIVE_D1_URL=http://127.0.0.1:18080/v1/systemone  # override endpoint
OPENSKYDIVE_PROVIDER_TIMEOUT=10                          # per-call bound (s)
```

`plan_from_audio` also works: voice chunks (raw PCM, wrapped as WAV by
the provider) ride along in the same single pass as the current frame —
native audio ingest, no separate STT hop. Every action still passes the
safety guard and OpenSkydive's input backend; d1 never touches the
desktop directly. Frames are sent downscaled to ≤960 px wide
(`D1OmniProvider(max_width=...)`) to bound prefill latency.

### Endpoint URL policy (local loopback only, no remote opt-in)

The d1-Omni endpoint URL (`OPENSKYDIVE_D1_URL`, default
`http://127.0.0.1:18080/v1/systemone`) must use `http://` or `https://`,
resolve exclusively to a loopback address (`localhost`, `127.0.0.0/8`, or
`::1`), have a valid port when specified, and carry no userinfo credentials
(`user:pass@host`). Remote/LAN hosts and credentialed URLs are rejected
before any HTTP request is made; there is no remote-endpoint opt-in. The
same policy applies to the real `urllib` HTTP transport while injected fake
transports remain usable in tests. Policy and transport errors surface as a
`ProviderError` with a fixed redacted message — the raw URL, credentials,
and query tokens are never echoed (query tokens in error context are shown
as `[redacted]`).

## Measured on this host (2026-12-16, RTX 3050 6 GB, Vulkan b13361)

Config: Paretrix Compact-33pc + Balanced mmproj, `-b 1024 -ub 512
-c 2048 --n-gpu-layers 99`, Dexter server co-resident. Warm latency
per `/v1/systemone` call (10 reps, median / p95) — Dexter gate is
~300 ms/call measured here, 133 ms vendor cadence on 4090-class:

| Case | Median | p95 | Notes |
|------|--------|-----|-------|
| text only (87 tok) | 35.5 ms | 37.4 ms | refund/billing correct |
| image grid 960×540 (469 tok) | 164.5 ms | 170.1 ms | correct cell 10/10 reps |
| audio only 1 s beep (92 tok) | 45.9 ms | 51.4 ms | correct choice |
| image + audio | 177.9 ms | 184.2 ms | both correct |

Memory: server VRAM **1,605 MiB** (vs Dexter server 2,694 MiB),
weights on disk 1,465 MiB total, RAM RSS ~961 MiB.
Cold first image call ~2.6 s (Vulkan pipeline warmup); warm steps
in the closed-loop proof: click step 186 ms (hit, pixel-verified),
done step 163 ms → planner-done. Two consecutive synthetic
perceive→click→re-perceive→done loops passed (`DONE`).

Empirical prompt rules learned live: keep criteria/question text
short or the one-batch input exceeds `-ub` (HTTP 500); send frames
≤960 px (provider default); the `present` noul gates loop-stop
reliably (0.10 absent vs ~0.9 visible) where the composite `done`
question does not (0.21). `-ub 1024` OOM-fragmented with Dexter
co-resident; `-ub 512` is the measured working config.

License: model weights under the LFM Open License v1.0 (see the repo
LICENSE); the Paretrix quantization is a community re-quantization —
verify provenance before any redistribution. OpenSkydive bundles no
weights.
