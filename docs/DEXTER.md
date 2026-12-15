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

`--backend dexter` selects `DexterProvider` (see `openskydive/providers.py`):

- Sends the current instruction + latest frame (in memory only) to a
  Dexter server at `OPENSKYDIVE_DEXTER_WS_URL` (default
  `ws://127.0.0.1:8765/ws`) using the `websockets` library if installed.
- Maps returned gestures (`move`/`click`/`double_click`/`right_click`/
  `scroll`/`hold`, integer x/y, `status`) onto OpenSkydive `Action`s, which
  then still pass through the safety guard and the Linux input backend —
  Dexter never touches the desktop directly in OpenSkydive.
- Without `websockets` or a reachable server it fails with setup
  instructions instead of pretending to work. The gesture-mapping logic
  is unit-tested with a fake transport (no GPU, no 4.4 GB download).

Weights are **never bundled** (`model.safetensors` is 4,433,456,944 bytes).
Serve it yourself, per Steelman Labs:

```bash
git clone https://github.com/Steelman-Labs/dexter
cd dexter/server
uv sync
uv run dexter-server serve --host 127.0.0.1 --port 8765 --device cuda:0   # GPU
pip install websockets   # client side, only needed for --backend dexter
OPENSKYDIVE_DEXTER_WS_URL=ws://127.0.0.1:8765/ws \
  python -m openskydive --backend dexter --instruction 'Click the Apply button'
```

Hardware reality (vendor-stated): a 4090-class GPU is the intended serve
target; Apple-silicon MLX works but at 700 ms+/step with degraded quality.
This ARM/Termux development host cannot serve it, so live Dexter inference
is **partial/not-verified** here — the provider, mapping and safety path
are verified; the model server is the user's machine.

Linux notes from Steelman Labs' client: X11 via XTEST/XInput2; Wayland via
`xdg-desktop-portal` RemoteDesktop/ScreenCast + PipeWire (GNOME 46
tested), printing only printable ASCII on Wayland. OpenSkydive's own
capture/input backends remain authoritative for the desktop it controls.

License: Apache-2.0 — use of the model/server is under Steelman Labs'
terms; OpenSkydive includes no Dexter code or weights.
