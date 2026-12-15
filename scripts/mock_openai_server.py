#!/usr/bin/env python3
"""Local OpenAI-compatible fixture server for end-to-end testing.

Serves POST /v1/chat/completions: extracts the user instruction text
from the request messages, runs the deterministic MockProvider over
it (frame content ignored beyond centre geometry), and returns the
actions as chat-completion JSON. Lets the real
OpenAICompatibleProvider HTTP path be exercised end to end on
localhost with no API key, no network beyond loopback, and no model.

Usage: python3 scripts/mock_openai_server.py --port 8766
Then:  OPENAI_API_KEY=test OPENAI_BASE_URL=http://127.0.0.1:8766/v1 \\
         python3 -m openskydive --backend openai-compatible \\
         --instruction "click at 42,77"
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from openskydive.frames import Frame
from openskydive.providers import MockProvider


def _instruction(payload: dict) -> str:
    try:
        content = payload["messages"][-1]["content"]
    except Exception:
        return ""
    if isinstance(content, str):
        return content
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            return str(part.get("text", ""))
    return ""


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode())
        except Exception:
            payload = {}
        instruction = _instruction(payload)
        frame = Frame(seq=0, timestamp=0.0, width=640, height=400,
                      source="fixture-server")
        provider = MockProvider()
        actions, history = [], []
        for _ in range(20):
            nxt = provider.plan(instruction, frame, history)
            if not nxt:
                break
            action = nxt[0]
            actions.append({"kind": action.kind, **action.args})
            history.append(action.describe())
        body = json.dumps({"choices": [{"message": {"content":
            json.dumps({"actions": actions})}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"listening on {args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
