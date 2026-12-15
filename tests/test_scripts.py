import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

from openskydive.frames import SyntheticFrameSource
from openskydive.providers import DexterProvider, OpenAICompatibleProvider

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "scripts" / "dexter_bridge.py"
SERVER = ROOT / "scripts" / "mock_openai_server.py"
FRAME = SyntheticFrameSource(320, 200).grab(0)


class TestDexterBridgeScript(unittest.TestCase):
    def test_bridge_subprocess_gestures(self):
        r = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=json.dumps({"instruction": "click at 7,8",
                              "frame_png_b64": ""}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["mode"], "simulated-manipulator")
        self.assertEqual([g["gesture"] for g in out["gestures"]],
                         ["move", "click"])
        self.assertEqual(out["gestures"][-1]["x"], 7)

    def test_provider_via_bridge_cmd_env(self):
        saved = os.environ.get("OPENSKYDIVE_DEXTER_CMD")
        os.environ["OPENSKYDIVE_DEXTER_CMD"] = f"{sys.executable} {BRIDGE}"
        try:
            acts = DexterProvider().plan("click at 11,12", FRAME, [])
        finally:
            if saved is None:
                os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
            else:
                os.environ["OPENSKYDIVE_DEXTER_CMD"] = saved
        self.assertEqual([a.kind for a in acts], ["move", "click"])
        self.assertEqual(acts[-1].args, {"x": 11, "y": 12})


class TestFixtureServerE2E(unittest.TestCase):
    def test_openai_compatible_against_fixture_server_subprocess(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--port", str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("fixture server did not start")
            provider = OpenAICompatibleProvider(
                "test-key", base_url=f"http://127.0.0.1:{port}/v1")
            acts = provider.plan("open editor and type hello", FRAME, [])
            kinds = [a.kind for a in acts]
            self.assertIn("open_app", kinds)
            self.assertIn("type", kinds)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
