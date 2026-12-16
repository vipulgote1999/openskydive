#!/usr/bin/env python3
"""Dexter bridge preset for OPENSKYDIVE_DEXTER_CMD.

Protocol (same envelope DexterProvider sends): JSON on stdin
{instruction, frame_png_b64, prev_frame_png_b64} -> JSON on stdout
{gestures:[{gesture,x,y}...], status, mode}.

- If DEXTER_CLIENT_CMD is set, the payload is forwarded to that real
  Steelman dexter client command and its JSON stdout is passed through.
  This is the integration point for a locally installed dexter client.
- Otherwise a deterministic simulated manipulator answers (click-at
  parsing), clearly labelled mode="simulated-manipulator" — useful for
  exercising the whole OpenSkydive loop without GPU/model weights.
  It is NOT Dexter-1 inference.
"""
import json
import os
import re
import shlex
import subprocess
import sys


def simulated(instruction: str) -> dict:
    low = instruction.lower()
    m = re.search(r"click at (\d+)\s*[, ]\s*(\d+)", low)
    if m:
        x, y = int(m.group(1)), int(m.group(2))
        gestures = [{"gesture": "move", "x": x, "y": y},
                    {"gesture": "click", "x": x, "y": y}]
    elif "click" in low:
        gestures = [{"gesture": "move", "x": 320, "y": 200},
                    {"gesture": "click", "x": 320, "y": 200}]
    elif "scroll" in low:
        gestures = [{"gesture": "scroll_down"}]
    else:
        gestures = [{"gesture": "move", "x": 320, "y": 200}]
    return {"mode": "simulated-manipulator", "status": "in_progress",
            "gestures": gestures}


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    client_cmd = os.environ.get("DEXTER_CLIENT_CMD", "").strip()
    if client_cmd:
        argv = shlex.split(client_cmd)
        r = subprocess.run(argv, input=json.dumps(payload), capture_output=True,
                           text=True, timeout=120)
        if r.returncode != 0:
            print(json.dumps({"error": (r.stderr or "dexter client failed")[:200]}))
            return 1
        sys.stdout.write(r.stdout)
        return 0
    print(json.dumps(simulated(str(payload.get("instruction", "")))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
