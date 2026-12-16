# Optional local backend: Dexter-1 0.8B (Steelman Labs)

Supplied by the project owner during development:

- Model: <https://huggingface.co/SteelmanLabs/Dexter-1-0.8B> — **Apache-2.0**
- Code/server/client/MCP: <https://github.com/Steelman-Labs/dexter> — Apache-2.0
- Base model: `Hcompany/Holo-3.1-0.8B` (Qwen 3.5 0.8B), fine-tuned by Steelman Labs.

## What it is (observed, from the model card)

Dexter-1 is a Vision-Language-Action model for computer use: given a short
instruction (e.g. `Click the "Apply" button`) it perceives the screen as
video — newest frame, a frame from 200 ms earlier, a zoomed crop around the
cursor, the last 2 s of mouse states — and predicts cursor gestures:
move, hold, click, double-click, right-click, scroll up/down. It is built
to be the *manipulator for an LLM planner*, but can run standalone. A
classifier also reports task status: in progress / done / impossible.

Published results are the vendor's (HardBench/ComponentBench with
gpt-6.2-sol as planner); OpenSkydive does not reproduce or claim them.

## How OpenSkydive uses it

`--backend dexter` selects `DexterProvider` (see `openskydive/providers.py`).
The provider speaks the server's **real binary `vla_protocol`** (msgpack
over websocket, protocol v106 — not JSON gestures):

1. **Probe at startup** (`--backend dexter`): a config handshake; the reply
   `server_config` names the model (`dexter-1-0.8b`) and is printed in the
   provider notice. The upstream server only starts listening *after* the
   weights are loaded, so an answered handshake proves the model is loaded.
   (An unrelated process merely holding the port fails this probe.)
2. **Per plan step**: `view` (display/wanted rects) → `warmup` (server runs
   a probe forward pass on our JPEG; cached server-side per capture size)
   → `session_begin` → `instruction` → 12 `obs` messages (JPEG frames at
   the server-fitted capture size, cursor state, increasing frame ids) →
   `ActionsMessage` rows `[x_norm, y_norm, left, right, scroll]`.
3. Rows map to OpenSkydive `Action`s (`dexter_rows_to_actions`): press
   onsets → click / double-click / right-click at the predicted point,
   scroll rows → scroll, motion-only chunks → move. Step status
   `complete`/`impossible` is latched per instruction so the session loop
   terminates instead of re-issuing the same final click. Every action
   still passes the safety guard and OpenSkydive's own input backend —
   Dexter never touches the desktop directly in OpenSkydive.

Frames too small for a served capture grid (e.g. the 320×200 synthetic
source) fall back to a virtual served-size display (1366×768) with the
frame stretched to it; coordinates scale back to frame pixels.

Client dependencies are optional and version-pinned (the transport fails
with an install hint otherwise):

```bash
pip install 'openskydive[dexter]'   # websockets>=16,<17, msgpack, Pillow
# (websockets 10.x is too old: it has no websockets.sync.client)
```

The legacy `OPENSKYDIVE_DEXTER_CMD` JSON bridge (gestures on stdout) still
works as an alternative transport and is unchanged.

## Endpoint URL policy (loopback-only, credential-free)

Dexter is a local backend and has no remote opt-in. The endpoint URL
(`OPENSKYDIVE_DEXTER_WS_URL`, default `ws://127.0.0.1:8765/ws`) must:

- use an explicit `ws://` scheme — `wss://` and remote/cloud servers are
  rejected (serve Dexter locally behind loopback);
- resolve exclusively to loopback addresses (`localhost`, `127.0.0.0/8`, or
  `::1`); private LAN and public remote hosts are rejected;
- carry no username/password/userinfo credentials (`user:pass@host`); and
- have a valid TCP port when one is specified.

The policy is enforced before any socket/websocket connect or lifecycle
probe (`DexterProvider`, the startup probe, `_dexter_lifecycle_for`, and
`server_lifecycle.port_ready`). `port_ready` only ever probes loopback `ws://`
hosts. Constructor/fake-transport fixtures still work without a live server,
but any real connection attempt to a non-policy URL fails fast with a
`ProviderError`.

URL-policy rejections use fixed, generic messages that never echo the raw
URL, credentials, query tokens, or fragments. Other transport/probe errors
are also redacted before being surfaced; query tokens are replaced with
`[redacted]`.

## Running the real model server

Weights are **never bundled** (`pretrained_model/model.safetensors` is
4,433,456,944 bytes; the server downloads them from Hugging Face on first
start). Serve it yourself, per Steelman Labs (repo layout v0.1.2:
`src/server`, Python ≥3.13 via `uv`):

```bash
git clone https://github.com/Steelman-Labs/dexter
cd dexter/src/server
uv sync    # heavy: torch (CUDA) + lerobot + transformers + flash-linear-attention
uv run dexter-server serve --host 127.0.0.1 --port 8766 --device cuda:0
```

Then use it from OpenSkydive:

```bash
OPENSKYDIVE_DEXTER_WS_URL=ws://127.0.0.1:8766/ws \
  python -m openskydive --backend dexter --instruction 'Click the Apply button'
```

Notes:

- Upstream examples use port 8765; if another app already holds that port,
  serve on a free one (e.g. 8766) and set `OPENSKYDIVE_DEXTER_WS_URL`
  accordingly. Only one client session holds the server at a time.
- If the server was started with `DEXTER_SERVER_KEY`, set the same value
  in `OPENSKYDIVE_DEXTER_KEY` on the client side.
- Raise `OPENSKYDIVE_PROVIDER_TIMEOUT` above the default 30 s when serving
  on CPU (one forward pass can take much longer than on GPU).

## Hardware reality

Vendor-stated: a 4090-class GPU is the intended serve target (the upstream
PyTorch server loads the checkpoint in fp32 — ~4.4 GB of weights plus
activations — so plan VRAM headroom accordingly); Apple-silicon MLX works
but at 700 ms+/step with degraded quality. CPU serving (`--device cpu`)
also loads and runs the same code path, just far slower per step.

On this development host (RTX 3050 6 GB, x86_64) it loads and serves
**live-verified 2026-12-16**: upstream server on `cuda:0` (~2.3 GB VRAM,
~300 ms per model call via the torch fallback path — the
flash-linear-attention fast path was unavailable), OpenSkydive probe
reporting `model=dexter-1-0.8b`, a synthetic session executing predicted
move/click actions, and a real 1920×1080 X11 frame yielding a centre
click prediction (plan-only). Ports 8765 and 8766 are held by an
unrelated app on this host (PhoneBoxAgent), so the server ran on 18765;
the weights download took ~25 min at this link's ~3 MB/s to the HF CDN
(`HF_HUB_DISABLE_XET=1` — the xet transfer path stalled badly here).

Linux notes from Steelman Labs' client: X11 via XTEST/XInput2; Wayland via
`xdg-desktop-portal` RemoteDesktop/ScreenCast + PipeWire (GNOME 46
tested), printing only printable ASCII on Wayland. OpenSkydive's own
capture/input backends remain authoritative for the desktop it controls.

License: Apache-2.0 — use of the model/server is under Steelman Labs'
terms; OpenSkydive includes no Dexter code or weights.
