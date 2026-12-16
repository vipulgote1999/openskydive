"""Live Wayland tests — opt-in only.

Run under a wlroots compositor (e.g. headless sway) with grim + wtype
(built from source on Termux, see docs/BUILDING-TOOLS.md) on PATH:

    WLR_BACKENDS=headless sway &
    WAYLAND_DISPLAY=wayland-1 OPENSKYDIVE_LIVE_WAYLAND=1 \\
        python3 -m unittest tests.test_live_wayland -v

Skipped unless OPENSKYDIVE_LIVE_WAYLAND=1, WAYLAND_DISPLAY is set, and
grim, wtype and foot are on PATH — so headless CI skips.
"""
import os
import shutil
import subprocess
import time
import unittest
from tempfile import TemporaryDirectory

LIVE = (os.environ.get("OPENSKYDIVE_LIVE_WAYLAND") == "1"
        and bool(os.environ.get("WAYLAND_DISPLAY"))
        and all(shutil.which(t) for t in ("grim", "wtype", "foot")))


def _decode_png_rgb(path):
    """Minimal stdlib PNG reader (8-bit RGB/RGBA, non-interlaced) —
    enough for grim captures; returns (width, height, rows-of-RGB)."""
    import struct
    import zlib
    data = open(path, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    pos = 8
    idat = bytearray()
    width = height = bitdepth = colortype = None
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        tag = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            width, height, bitdepth, colortype = struct.unpack(">IIBB", chunk[:10])
        elif tag == b"IDAT":
            idat.extend(chunk)
        elif tag == b"IEND":
            break
        pos += 12 + length
    assert bitdepth == 8 and colortype in (2, 6), (bitdepth, colortype)
    bpp = 3 if colortype == 2 else 4
    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    rows = []
    prev = bytearray(stride)
    off = 0
    for _y in range(height):
        filt = raw[off]
        line = bytearray(raw[off + 1:off + 1 + stride])
        off += 1 + stride
        if filt == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + (left + prev[i]) // 2) & 0xFF
        elif filt == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        elif filt != 0:
            raise AssertionError(f"unknown PNG filter {filt}")
        if bpp == 3:
            rows.append(bytes(line))
        else:
            rgb = bytearray(width * 3)
            rgb[0::3] = line[0::4]
            rgb[1::3] = line[1::4]
            rgb[2::3] = line[2::4]
            rows.append(bytes(rgb))
        prev = line
    return width, height, rows


@unittest.skipUnless(LIVE, "live Wayland test: OPENSKYDIVE_LIVE_WAYLAND=1 + WAYLAND_DISPLAY + grim/wtype/foot")
class TestLiveWayland(unittest.TestCase):
    def test_capture_returns_real_png(self):
        from openskydive.frames import resolve_frame_source

        src, _ = resolve_frame_source("wayland")
        frame = src.grab(0)
        self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(frame.encoded), 100)

    def test_typing_into_foot_writes_proof_file(self):
        from openskydive.input_backends import WaylandInputBackend

        backend = WaylandInputBackend()
        self.assertEqual(backend.tool, "wtype")  # ydotool is /dev/uinput-blocked here
        with TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            foot = subprocess.Popen(["foot"])
            try:
                time.sleep(3.0)
                backend.type_text(f"echo wayland-live > {proof}")
                backend.press_key(("Return",))
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "foot shell received no typed command via wtype")
                self.assertEqual(open(proof).read().strip(), "wayland-live")
            finally:
                foot.terminate()


@unittest.skipUnless(
    LIVE and shutil.which("notify-send")
    and os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
    "needs notify-send + session bus + running notification daemon (mako/swaync/dunst)")
class TestLiveWaylandOverlay(unittest.TestCase):
    def test_notification_changes_screenshot(self):
        from openskydive.frames import resolve_frame_source
        from openskydive.overlay import WaylandOverlay

        src, _ = resolve_frame_source("wayland")
        before = src.grab(0).encoded
        ov = WaylandOverlay()
        ov.show_text("OpenSkydive Wayland overlay proof")
        time.sleep(1.5)
        after = src.grab(1).encoded
        self.assertNotEqual(before, after)
        self.assertTrue(any(e.get("delivered") for e in ov.events
                            if e["kind"] == "overlay_text"))


@unittest.skipUnless(LIVE, "live layer-shell test needs WAYLAND_DISPLAY + grim/wtype/foot")
class TestLiveLayerShellOverlay(unittest.TestCase):
    def test_layer_shell_changes_screenshot(self):
        import ctypes
        try:
            ctypes.CDLL("libgtk-layer-shell.so.0")
        except OSError:
            try:
                ctypes.CDLL("libgtk-layer-shell.so")
            except OSError:
                self.skipTest("libgtk-layer-shell not installed")
        from openskydive.frames import resolve_frame_source
        from openskydive.overlay import LayerShellOverlay

        src, _ = resolve_frame_source("wayland")
        before = src.grab(0).encoded
        ov = LayerShellOverlay()
        try:
            ov.show_text("OpenSkydive layer-shell overlay proof")
            ov.pump()
            time.sleep(0.5)
            ov.pump()
            after = src.grab(1).encoded
        finally:
            ov.close()
        self.assertNotEqual(before, after)


@unittest.skipUnless(
    LIVE and os.environ.get("OPENSKYDIVE_WAYLAND_OUTPUT"),
    "needs OPENSKYDIVE_WAYLAND_OUTPUT set by the sway wrapper")
class TestLiveWaylandNamedOutput(unittest.TestCase):
    def test_capture_named_output(self):
        from openskydive.frames import resolve_frame_source

        src, _ = resolve_frame_source("wayland")
        frame = src.grab(0)
        self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(frame.encoded), 100)


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_WLVIRTUAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs wlvirtual live wrapper (sway + foot, WAYLAND_DISPLAY set)")
class TestLiveWlVirtualTyping(unittest.TestCase):
    def test_wlvirtual_types_into_foot(self):
        from openskydive.wlvirtual import WlVirtualKeyboardClient

        with TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            foot = subprocess.Popen(["foot"])
            client = WlVirtualKeyboardClient()
            try:
                time.sleep(5.0)
                client.type_text(f"echo wlvirtual-live > {proof}\n")
                deadline = time.time() + 8
                ok = False
                while time.time() < deadline:
                    if (os.path.exists(proof)
                            and open(proof).read().strip() == "wlvirtual-live"):
                        ok = True
                        break
                    time.sleep(0.25)
                self.assertTrue(
                    ok, "foot shell received no typed command via wlvirtual")
            finally:
                client.close()
                foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_WLPOINTER") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and os.environ.get("SWAYSOCK")
    and shutil.which("foot"),
    "needs wlpointer live wrapper (sway + SWAYSOCK + foot)")
class TestLiveWlPointerClickFocus(unittest.TestCase):
    def _foot_nodes(self):
        import json as _json
        out = subprocess.run(["swaymsg", "-t", "get_tree"],
                             capture_output=True, text=True, timeout=15)
        tree = _json.loads(out.stdout)
        nodes = []

        def walk(n):
            if n.get("app_id") == "foot":
                nodes.append((n["id"], n["rect"], bool(n.get("focused"))))
            for c in n.get("nodes", []):
                walk(c)
            for c in n.get("floating_nodes", []):
                walk(c)

        walk(tree)
        return nodes

    def test_pointer_click_transfers_focus(self):
        from openskydive.wlpointer import WlVirtualPointerClient

        feet = [subprocess.Popen(["foot"])]
        client = WlVirtualPointerClient()
        try:
            time.sleep(3.0)
            feet.append(subprocess.Popen(["foot"]))
            time.sleep(3.0)
            before = self._foot_nodes()
            focused_before = [i for i, _r, f in before if f]
            target = next((r for _i, r, f in before if not f), None)
            self.assertTrue(focused_before and target is not None, before)
            cx = target["x"] + target["width"] // 2
            cy = target["y"] + target["height"] // 2
            client.click_at(cx, cy)
            time.sleep(1.0)
            after = self._foot_nodes()
            focused_after = [i for i, _r, f in after if f]
            self.assertTrue(focused_after, after)
            self.assertNotEqual(focused_before, focused_after)
        finally:
            client.close()
            for foot in feet:
                foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_WLPOINTER") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and os.environ.get("SWAYSOCK")
    and shutil.which("foot"),
    "needs wlpointer live wrapper (sway + SWAYSOCK + foot)")
class TestLiveWlPointerDragScroll(unittest.TestCase):
    def _foot_rects(self):
        import json as _json
        out = subprocess.run(["swaymsg", "-t", "get_tree"],
                             capture_output=True, text=True, timeout=15)
        tree = _json.loads(out.stdout)
        rects = []

        def walk(n):
            if n.get("app_id") == "foot":
                rects.append(n["rect"])
            for c in n.get("nodes", []):
                walk(c)
            for c in n.get("floating_nodes", []):
                walk(c)

        walk(tree)
        return rects

    def test_drag_floating_window_moves_it(self):
        from openskydive.input_backends import WaylandInputBackend

        foot = subprocess.Popen(["foot"])
        try:
            time.sleep(3.0)
            subprocess.run(["swaymsg", "floating", "enable"],
                           capture_output=True, timeout=15)
            time.sleep(1.0)
            before = self._foot_rects()
            self.assertTrue(before)
            r = before[0]
            cx, cy = r["x"] + r["width"] // 2, r["y"] + r["height"] // 2
            # Backend drag: ydotool when present, else sway IPC move
            # fallback (pointer grab does not engage under headless
            # sway with virtual devices — see ROADMAP loop-26/30).
            WaylandInputBackend().drag(cx, cy, cx + 120, cy + 80)
            time.sleep(1.0)
            after = self._foot_rects()
            self.assertTrue(after)
            moved = (abs(after[0]["x"] - r["x"]) > 40
                     or abs(after[0]["y"] - r["y"]) > 40)
            self.assertTrue(moved, f"window did not move: {r} -> {after[0]}")
        finally:
            foot.terminate()

    def test_scroll_changes_screenshot(self):
        from openskydive.frames import resolve_frame_source
        from openskydive.wlpointer import WlVirtualPointerClient

        foot = subprocess.Popen(
            ["foot", "-e", "sh", "-c", "seq 1 200; sleep 30"])
        client = WlVirtualPointerClient()
        try:
            time.sleep(4.0)
            src, _ = resolve_frame_source("wayland")
            before = src.grab(0).encoded
            client.motion_to(640, 360)
            client.scroll("up", amount=10)
            time.sleep(1.0)
            after = src.grab(1).encoded
            self.assertNotEqual(before, after)
        finally:
            client.close()
            foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalCapture(unittest.TestCase):
    def test_portal_frame_source_captures_png(self):
        from openskydive.portal import PortalFrameSource

        src = PortalFrameSource(capture_timeout=25)
        try:
            frame = src.grab(0)
            self.assertTrue(frame.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual((frame.width, frame.height), (1280, 720))
            # Static desktops produce no new screencopy frames
            # (damage-driven): opening a window damages the output,
            # unblocking the second grab on the same pipeline.
            subprocess.run(["swaymsg", "exec", "foot"],
                           capture_output=True, timeout=15)
            time.sleep(2.0)
            frame2 = src.grab(1)  # same persistent pipeline, next frame
            self.assertTrue(frame2.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual((frame2.width, frame2.height), (1280, 720))
        finally:
            src.close()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalAgentLoop(unittest.TestCase):
    def test_portal_perceive_type_perceive_loop(self):
        import tempfile
        from openskydive.portal import PortalFrameSource
        from openskydive.wlvirtual import WlVirtualKeyboardClient

        with tempfile.TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            foot = subprocess.Popen(["foot"])
            src = PortalFrameSource(capture_timeout=25)
            kb = WlVirtualKeyboardClient()
            try:
                time.sleep(3.0)
                frame0 = src.grab(0)
                self.assertTrue(frame0.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
                kb.type_text(f"echo portal-loop > {proof}\n")
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "foot shell received no typed command via wlvirtual")
                time.sleep(1.0)
                frame1 = src.grab(1)
                self.assertTrue(frame1.encoded.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertNotEqual(frame0.encoded, frame1.encoded)
            finally:
                src.close()
                kb.close()
                foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalSessionLoop(unittest.TestCase):
    def test_session_driven_portal_loop(self):
        import tempfile
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import MockProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        with tempfile.TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            foot = subprocess.Popen(["foot"])
            src = PortalFrameSource(capture_timeout=25)
            session = AgentSession(
                src, WaylandInputBackend(), MockProvider(),
                guard=SafetyGuard(), overlay=None,
                config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                     first_frame_timeout=30.0))
            try:
                time.sleep(3.0)
                result = session.run_instruction(
                    f"type echo portal-session > {proof}")
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "foot shell received no typed command via wlvirtual")
                self.assertEqual(open(proof).read().strip(), "portal-session")
            finally:
                src.close()
                foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalHttpSession(unittest.TestCase):
    def test_http_provider_drives_portal_session_loop(self):
        import socket
        import sys
        import tempfile
        from pathlib import Path
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import OpenAICompatibleProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        root = Path(__file__).resolve().parent.parent
        server_script = root / "scripts" / "mock_openai_server.py"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = subprocess.Popen(
            [sys.executable, str(server_script), "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        foot = None
        src = None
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
            with tempfile.TemporaryDirectory() as d:
                proof = os.path.join(d, "proof.txt")
                foot = subprocess.Popen(["foot"])
                src = PortalFrameSource(capture_timeout=45)
                provider = OpenAICompatibleProvider(
                    "test-key", base_url=f"http://127.0.0.1:{port}/v1")
                session = AgentSession(
                    src, WaylandInputBackend(), provider,
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                         first_frame_timeout=60.0))
                time.sleep(3.0)
                result = session.run_instruction(
                    f"type echo portal-http > {proof}")
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "foot shell received no typed command via HTTP-driven session")
                self.assertEqual(open(proof).read().strip(), "portal-http")
        finally:
            if src is not None:
                src.close()
            if foot is not None:
                foot.terminate()
            server.terminate()
            try:
                server.wait(timeout=5)
            except Exception:
                server.kill()


import json as _json


def _sway_titles():
    out = subprocess.run(["swaymsg", "-t", "get_tree"],
                         capture_output=True, text=True, timeout=10)
    titles = []

    def walk(node):
        if node.get("type") == "con" and node.get("name"):
            titles.append(node["name"])
        for child in node.get("nodes", []):
            walk(child)

    walk(_json.loads(out.stdout or "{}"))
    return titles


def _focused_id():
    out = subprocess.run(["swaymsg", "-t", "get_tree"],
                         capture_output=True, text=True, timeout=10)
    found = []

    def walk(node):
        if node.get("focused"):
            found.append(node.get("id"))
        for child in node.get("nodes", []):
            walk(child)

    walk(_json.loads(out.stdout or "{}"))
    return found[0] if found else None


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalDexterSession(unittest.TestCase):
    def test_dexter_bridge_click_transfers_focus(self):
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import DexterProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        bridge = (Path(__file__).resolve().parent.parent
                  / "scripts" / "dexter_bridge.py")
        foot1 = subprocess.Popen(["foot"])
        foot2 = None
        src = None
        try:
            time.sleep(3.0)
            foot2 = subprocess.Popen(["foot"])
            time.sleep(3.0)
            before = _focused_id()
            self.assertTrue(before)
            titles = _sway_titles()
            if len(titles) >= 2:
                target = (1280 // 4, 720 // 2)
            else:
                target = (1280 // 2, 720 // 2)
            src = PortalFrameSource(capture_timeout=45)
            with patch.dict(os.environ,
                            {"OPENSKYDIVE_DEXTER_CMD":
                             f"{sys.executable} {bridge}"}):
                provider = DexterProvider()
                session = AgentSession(
                    src, WaylandInputBackend(), provider,
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                         first_frame_timeout=60.0,
                                         max_steps=2))
                result = session.run_instruction(
                    f"click at {target[0]}, {target[1]}")
            self.assertTrue(any("click" in e for e in result.executed),
                            result.events)
            time.sleep(1.0)
            self.assertNotEqual(_focused_id(), before)
        finally:
            if src is not None:
                src.close()
            foot1.terminate()
            if foot2 is not None:
                foot2.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalRealtimeSession(unittest.TestCase):
    def test_audio_chunks_click_transfers_focus(self):
        import sys
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import RealtimeAudioProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig
        from openskydive.voice import StreamingAudioChunkSource

        foot1 = subprocess.Popen(["foot"])
        foot2 = None
        src = None
        source = None
        try:
            time.sleep(3.0)
            foot2 = subprocess.Popen(["foot"])
            time.sleep(3.0)
            before = _focused_id()
            self.assertTrue(before)
            if len(_sway_titles()) >= 2:
                tx, ty = 1280 // 4, 720 // 2
            else:
                tx, ty = 1280 // 2, 720 // 2
            sent = []

            def transport(events):
                sent.extend(events)
                return [{"type": "response.output_item.added",
                         "item": {"type": "function_call", "name": "click",
                                  "arguments": _json.dumps(
                                      {"kind": "click", "x": tx, "y": ty})}}]

            script = ("import sys; sys.stdout.buffer.write(b'\\x01\\x02'); "
                      "sys.stdout.buffer.flush()")
            source = StreamingAudioChunkSource([sys.executable, "-c", script])
            self.assertTrue(source.start())
            src = PortalFrameSource(capture_timeout=45)
            session = AgentSession(
                src, WaylandInputBackend(),
                RealtimeAudioProvider(transport=transport),
                guard=SafetyGuard(), overlay=None,
                config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                     first_frame_timeout=60.0))
            try:
                result = session.run_audio_instruction(source.chunks())
            finally:
                source.close()
            self.assertTrue(any("click" in e for e in result.executed),
                            result.events)
            self.assertTrue(any(e["type"] == "input_audio_buffer.append"
                                for e in sent))
            time.sleep(1.0)
            self.assertNotEqual(_focused_id(), before)
        finally:
            if src is not None:
                src.close()
            if source is not None:
                source.close()
            foot1.terminate()
            if foot2 is not None:
                foot2.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalVoiceStreamEarlyAction(unittest.TestCase):
    def test_early_action_on_partial_before_final_transcript(self):
        import sys
        import tempfile
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import MockProvider
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig
        from openskydive.voice import StreamingSpeechInput

        foot = subprocess.Popen(["foot"])
        src = None
        source = None
        try:
            with tempfile.TemporaryDirectory() as d:
                proof = os.path.join(d, "proof.txt")
                script = ("import sys,time; "
                          f"print('type echo voice-live > {proof}', flush=True); "
                          "time.sleep(30); "
                          f"print('type echo voice-live > {proof}', flush=True)")
                source = StreamingSpeechInput([sys.executable, "-c", script])
                self.assertTrue(source.start())
                partial = source.next_partial(timeout=10)
                self.assertEqual(partial, f"type echo voice-live > {proof}")
                src = PortalFrameSource(capture_timeout=45)
                session = AgentSession(
                    src, WaylandInputBackend(), MockProvider(),
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                         first_frame_timeout=60.0))
                time.sleep(3.0)
                # Act on the partial now; the final line (30s later) is
                # never consumed by this test.
                result = session.run_instruction(partial)
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "no typed command from early partial action")
                self.assertEqual(open(proof).read().strip(), "voice-live")
        finally:
            if source is not None:
                source.close()
            if src is not None:
                src.close()
            foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalFallbackSession(unittest.TestCase):
    def test_dead_primary_falls_back_to_mock_typing(self):
        import tempfile
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.providers import (FallbackProvider, MockProvider,
                                           OpenAICompatibleProvider)
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        foot = subprocess.Popen(["foot"])
        src = None
        try:
            with tempfile.TemporaryDirectory() as d:
                proof = os.path.join(d, "proof.txt")
                src = PortalFrameSource(capture_timeout=45)
                provider = FallbackProvider([
                    OpenAICompatibleProvider(
                        "k", base_url="http://127.0.0.1:9/v1", timeout=2.0),
                    MockProvider()])
                session = AgentSession(
                    src, WaylandInputBackend(), provider,
                    guard=SafetyGuard(), overlay=None,
                    config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                         first_frame_timeout=60.0))
                time.sleep(3.0)
                result = session.run_instruction(
                    f"type echo fallback-live > {proof}")
                self.assertTrue(result.executed, result.events)
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                self.assertTrue(os.path.exists(proof),
                                "fallback mock typed no command")
                self.assertEqual(open(proof).read().strip(), "fallback-live")
        finally:
            if src is not None:
                src.close()
            foot.terminate()


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_WLVIRTUAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("grim"),
    "needs WAYLAND_DISPLAY + grim (headless sway)")
class TestLiveLayerShellStyle(unittest.TestCase):
    def test_layer_shell_restyled_visible_in_grim_capture(self):
        import tempfile
        from openskydive.overlay import LayerShellOverlay

        overlay = LayerShellOverlay()
        try:
            with tempfile.TemporaryDirectory() as d:
                before = os.path.join(d, "before.png")
                after = os.path.join(d, "after.png")
                overlay.show_text("style proof")
                overlay.pump()
                time.sleep(0.5)
                overlay.pump()
                subprocess.run(["grim", before], check=True, timeout=30)
                overlay.set_style(bg="#ff0000", fg="#ffffff", font_size=24)
                overlay.show_text("style proof")
                for _ in range(5):
                    overlay.pump()
                    time.sleep(0.2)
                subprocess.run(["grim", after], check=True, timeout=30)
                self.assertNotEqual(open(before, "rb").read(),
                                    open(after, "rb").read())
        finally:
            overlay.close()


    def test_layer_shell_annotate_visible_in_grim_capture(self):
        import tempfile
        from openskydive.overlay import LayerShellOverlay

        overlay = LayerShellOverlay()
        try:
            with tempfile.TemporaryDirectory() as d:
                before = os.path.join(d, "before.png")
                after = os.path.join(d, "after.png")
                overlay.show_text("annotate proof")
                overlay.pump()
                time.sleep(0.5)
                overlay.pump()
                subprocess.run(["grim", before], check=True, timeout=30)
                overlay.annotate(100, 60, 30, "here")
                overlay.pump()
                time.sleep(0.5)
                overlay.pump()
                subprocess.run(["grim", after], check=True, timeout=30)
                self.assertNotEqual(open(before, "rb").read(),
                                    open(after, "rb").read())
        finally:
            overlay.close()


    def test_layer_shell_annotate_circle_positioned_in_grim_capture(self):
        # F5 positioned annotations: the cairo circle must appear at
        # the requested coordinates (ring band around (300,250)),
        # while far-away desktop pixels stay identical.
        import tempfile
        from openskydive.overlay import LayerShellOverlay

        cx, cy, r = 300, 250, 40
        overlay = LayerShellOverlay()
        try:
            with tempfile.TemporaryDirectory() as d:
                before = os.path.join(d, "before.png")
                after = os.path.join(d, "after.png")
                overlay.show_text("position proof")
                overlay.pump()
                time.sleep(0.5)
                overlay.pump()
                subprocess.run(["grim", before], check=True, timeout=30)
                overlay.annotate(cx, cy, r, "here")
                overlay.pump()
                time.sleep(0.5)
                for _ in range(3):
                    overlay.pump()
                    time.sleep(0.2)
                subprocess.run(["grim", after], check=True, timeout=30)
                bw, bh, brows = _decode_png_rgb(before)
                aw, ah, arows = _decode_png_rgb(after)
            ev = [e for e in overlay.events if e["kind"] == "annotate"]
            self.assertTrue(ev and ev[-1].get("positioned"),
                            f"annotation not positioned: {ev}")
        finally:
            overlay.close()
        self.assertEqual((bw, bh), (aw, ah))

        def px(rows, x, y):
            i = x * 3
            return rows[y][i:i + 3]

        ring_changed = 0
        for y in range(cy - r - 6, cy + r + 7):
            for x in range(cx - r - 6, cx + r + 7):
                if not (0 <= x < bw and 0 <= y < bh):
                    continue
                dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
                if r - 6 <= dist <= r + 6 and px(brows, x, y) != px(arows, x, y):
                    ring_changed += 1
        self.assertGreaterEqual(
            ring_changed, 20,
            f"circle ring at ({cx},{cy}) r={r} not visible: {ring_changed} px changed")

        far_changed = 0
        for y in range(bh * 2 // 3, bh - 8, 3):
            for x in range(bw * 3 // 4, bw - 8, 3):
                if px(brows, x, y) != px(arows, x, y):
                    far_changed += 1
        self.assertEqual(far_changed, 0,
                         f"far desktop pixels changed: {far_changed}")

    def test_layer_shell_two_annotations_simultaneous_in_grim_capture(self):
        # F5 multi-annotation: two circles at different coordinates
        # must both be visible in the same capture, far pixels intact.
        import tempfile
        from openskydive.overlay import LayerShellOverlay

        centres = [(300, 250, 40), (700, 450, 30)]
        overlay = LayerShellOverlay()
        try:
            with tempfile.TemporaryDirectory() as d:
                before = os.path.join(d, "before.png")
                after = os.path.join(d, "after.png")
                overlay.show_text("multi proof")
                overlay.pump()
                time.sleep(0.5)
                overlay.pump()
                subprocess.run(["grim", before], check=True, timeout=30)
                for (cx, cy, r) in centres:
                    overlay.annotate(cx, cy, r, "here")
                    overlay.pump()
                    time.sleep(0.3)
                for _ in range(3):
                    overlay.pump()
                    time.sleep(0.2)
                subprocess.run(["grim", after], check=True, timeout=30)
                bw, bh, brows = _decode_png_rgb(before)
                aw, ah, arows = _decode_png_rgb(after)
            ev = [e for e in overlay.events if e["kind"] == "annotate"]
            self.assertEqual(len(ev), 2)
            self.assertTrue(all(e.get("positioned") for e in ev),
                            f"annotations not positioned: {ev}")
        finally:
            overlay.close()

        self.assertEqual((bw, bh), (aw, ah))

        def px(rows, x, y):
            i = x * 3
            return rows[y][i:i + 3]

        for (cx, cy, r) in centres:
            ring_changed = 0
            for y in range(cy - r - 6, cy + r + 7):
                for x in range(cx - r - 6, cx + r + 7):
                    if not (0 <= x < bw and 0 <= y < bh):
                        continue
                    dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
                    if r - 6 <= dist <= r + 6 and px(brows, x, y) != px(arows, x, y):
                        ring_changed += 1
            self.assertGreaterEqual(
                ring_changed, 20,
                f"circle at ({cx},{cy}) r={r} not visible: {ring_changed} px")

        far_changed = 0
        for y in range(bh * 2 // 3, bh - 8, 3):
            for x in range(bw * 3 // 4, bw - 8, 3):
                if px(brows, x, y) != px(arows, x, y):
                    far_changed += 1
        self.assertEqual(far_changed, 0,
                         f"far desktop pixels changed: {far_changed}")


@unittest.skipUnless(
    os.environ.get("OPENSKYDIVE_LIVE_PORTAL") == "1"
    and os.environ.get("WAYLAND_DISPLAY")
    and shutil.which("foot"),
    "needs portal live wrapper (dbus+sway+pipewire+wireplumber+portal-wlr backend)")
class TestLivePortalDragSession(unittest.TestCase):
    def test_drag_action_moves_foot_window(self):
        from openskydive.actions import Action
        from openskydive.input_backends import WaylandInputBackend
        from openskydive.portal import PortalFrameSource
        from openskydive.safety import SafetyGuard
        from openskydive.session import AgentSession, SessionConfig

        class StubDragProvider:
            name = "stub-drag"

            def __init__(self):
                self.calls = 0

            def plan(self, instruction, frame, history):
                self.calls += 1
                if self.calls == 1:
                    return [Action("drag", {"x1": 400, "y1": 200,
                                             "x": 520, "y": 280}, "stub")]
                return []

        def rects():
            out = subprocess.run(["swaymsg", "-t", "get_tree"],
                                 capture_output=True, text=True, timeout=10)
            found = []

            def walk(node):
                r = node.get("rect") or {}
                if node.get("type") in ("con", "floating_con") and r.get("width"):
                    found.append((r.get("x", 0), r.get("y", 0),
                                  r["width"], r["height"]))
                for child in node.get("nodes", []):
                    walk(child)
                for child in node.get("floating_nodes", []):
                    walk(child)

            walk(_json.loads(out.stdout or "{}"))
            return found

        foot = subprocess.Popen(["foot"])
        src = None
        try:
            time.sleep(3.0)
            subprocess.run(["swaymsg", "[app_id=foot] floating enable"],
                           capture_output=True, text=True, timeout=15)
            time.sleep(1.0)
            before = rects()
            self.assertTrue(before)
            src = PortalFrameSource(capture_timeout=30)
            session = AgentSession(
                src, WaylandInputBackend(), StubDragProvider(),
                guard=SafetyGuard(), overlay=None,
                config=SessionConfig(fps=1, frame_wait_timeout=25.0,
                                     first_frame_timeout=120.0, max_steps=3))
            result = session.run_instruction("drag the window")
            self.assertTrue(any("drag" in e for e in result.executed),
                            result.events)
            time.sleep(1.0)
            after = rects()
            self.assertNotEqual(after, before)
        finally:
            if src is not None:
                src.close()
            foot.terminate()


if __name__ == "__main__":
    unittest.main()
