"""Local task + latency benchmark (headless, deterministic).

Measures: synthetic frame-grab cost, and a small scripted task suite
(open/type, click-at-coords, circle/type, risky-denied) through the
real closed loop — perceiving fresh frames between steps, with
per-step latency from event timestamps (perceived→perceived gaps).

This is a *local regression harness*, not an OSWorld/GPT-class claim:
the planner is the deterministic mock, the desktop is synthetic.
Results are recorded in docs/BENCHMARKS.md.
"""
from __future__ import annotations

import statistics
import time

from .actions import Action
from .frames import SyntheticFrameSource
from .input_backends import SyntheticInputBackend
from .overlay import HeadlessOverlay
from .providers import MockProvider, OpenAICompatibleProvider
from .safety import SafetyGuard
from .session import AgentSession, SessionConfig

TASKS = [
    ("open-and-type", "open editor and type hello", {"open_app", "type"}),
    ("click-coords", "click at 42,77", {"click"}),
    ("circle-and-type", "circle the save button and type hello",
     {"annotate", "type"}),
]
RISKY_TASK = ("risky-denied", "send message: hello from benchmark")


def _session() -> AgentSession:
    return AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))


def _kinds(executed: list[str]) -> list[str]:
    return [e.split()[0] for e in executed if e.split()]


def _step_median_ms(result) -> float | None:
    stamps = [e.ts for e in result.events if e.kind == "perceived"]
    gaps = [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]
    return round(statistics.median(gaps), 2) if gaps else None


# Scored multi-step tasks (F14 local harness): a task passes only when
# the executed action-kind sequence matches `expected` exactly (order
# matters) and the denied count matches. Local mock/fixture planners
# only — this is an OSWorld-*style* shape, not an OSWorld result.
SCORED_TASKS = [
    {"name": "open-circle-type",
     "instruction": "open editor, circle the save button and type hello",
     "expected": ["open_app", "annotate", "type"],
     "provider": "mock", "expect_denied": 0},
    {"name": "click-coords",
     "instruction": "click at 42,77",
     "expected": ["move", "click"],
     "provider": "mock", "expect_denied": 0},
    {"name": "circle-and-type",
     "instruction": "circle the save button and type hello",
     "expected": ["annotate", "type"],
     "provider": "mock", "expect_denied": 0},
    {"name": "type-only",
     "instruction": "type hello world",
     "expected": ["type"],
     "provider": "mock", "expect_denied": 0},
    {"name": "risky-denied",
     "instruction": "send message: hello from scored benchmark",
     "expected": [],
     "provider": "mock", "expect_denied": 1},
    {"name": "fixture-click-type",
     "instruction": "click then type (fixture transport)",
     "expected": ["click", "type"],
     "provider": "fixture-transport", "expect_denied": 0},
]


def _action_latencies_ms(result) -> list[float]:
    """Per-step perceived→completed latency (ms), in execution order.
    Overlay actions complete via 'overlay' events, desktop actions
    via 'executed' events."""
    latencies = []
    last_perceived = None
    for ev in result.events:
        if ev.kind == "perceived":
            last_perceived = ev.ts
        elif ev.kind in ("executed", "overlay") and last_perceived is not None:
            latencies.append(round((ev.ts - last_perceived) * 1000, 2))
            last_perceived = None
    return latencies


def _fixture_session() -> AgentSession:
    """Session driven by OpenAICompatibleProvider over a fake
    transport that returns one scripted action per plan call."""
    import json as _json
    script = [
        {"kind": "click", "x": 10, "y": 20},
        {"kind": "type", "text": "hello\n"},
    ]
    calls = {"n": 0}

    def transport(payload):
        i = calls["n"]
        calls["n"] += 1
        actions = [script[i]] if i < len(script) else []
        return {"choices": [{"message": {"content":
                _json.dumps({"actions": actions})}}]}

    return AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        OpenAICompatibleProvider("fixture-key", transport=transport),
        guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))


def run_scored_benchmark() -> dict:
    """Run SCORED_TASKS through the real closed loop; score = exact
    ordered-sequence passes. Per-step latency from event timestamps."""
    tasks = []
    for spec in SCORED_TASKS:
        session = (_fixture_session() if spec["provider"] == "fixture-transport"
                   else _session())
        t0 = time.perf_counter()
        result = session.run_instruction(spec["instruction"])
        elapsed = round(time.perf_counter() - t0, 3)
        actual = _kinds(result.executed)
        passed = (actual == spec["expected"]
                  and len(result.denied) == spec["expect_denied"])
        tasks.append({
            "name": spec["name"],
            "provider": spec["provider"],
            "instruction": spec["instruction"],
            "expected": list(spec["expected"]),
            "actual": actual,
            "denied": len(result.denied),
            "passed": passed,
            "elapsed_s": elapsed,
            "step_median_ms": _step_median_ms(result),
            "action_latencies_ms": _action_latencies_ms(result),
            "frames_consumed": result.frames_consumed,
        })
    score = sum(1 for t in tasks if t["passed"])
    return {
        "tasks": tasks,
        "score": score,
        "total": len(tasks),
        "all_passed": score == len(tasks),
        "note": ("local scored harness (mock/fixture planners, synthetic "
                 "desktop) — OSWorld-style shape, not an OSWorld result"),
    }


def format_scored_report(report: dict) -> str:
    lines = [
        "OpenSkydive scored benchmark (multi-step, local mock/fixture)",
        f"note: {report['note']}",
    ]
    for t in report["tasks"]:
        verdict = "PASS" if t["passed"] else "FAIL"
        lines.append(
            f"{verdict} {t['name']} [{t['provider']}]: "
            f"expected={t['expected']} actual={t['actual']} "
            f"denied={t['denied']} elapsed={t['elapsed_s']}s "
            f"step_median={t['step_median_ms']}ms "
            f"action_latencies_ms={t['action_latencies_ms']}")
    lines.append(f"SCORE: {report['score']}/{report['total']}")
    lines.append(f"ALL PASS: {report['all_passed']}")
    return "\n".join(lines)


def measure_fixture_http_latency(reps: int = 10) -> float:
    """Median plan() latency (ms) against the shipped fixture server
    over a real localhost socket (scripts/mock_openai_server.py)."""
    import socket
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    server = root / "scripts" / "mock_openai_server.py"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    proc = subprocess.Popen(
        [sys.executable, str(server), "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("fixture server did not start")
        provider = OpenAICompatibleProvider(
            "bench-key", base_url=f"http://127.0.0.1:{port}/v1")
        frame = SyntheticFrameSource(320, 200).grab(0)
        timings = []
        for _ in range(reps):
            t0 = time.perf_counter()
            provider.plan("click at 42,77", frame, [])
            timings.append((time.perf_counter() - t0) * 1000)
        return round(statistics.median(timings), 3)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def measure_dexter_bridge_latency(reps: int = 10) -> float:
    """Median plan() latency (ms) via the shipped dexter_bridge cmd
    transport (simulated manipulator subprocess, real exec per call)."""
    import os
    import sys
    from pathlib import Path

    from .providers import DexterProvider

    root = Path(__file__).resolve().parent.parent
    cmd = f"{sys.executable} {root / 'scripts' / 'dexter_bridge.py'}"
    saved = os.environ.get("OPENSKYDIVE_DEXTER_CMD")
    os.environ["OPENSKYDIVE_DEXTER_CMD"] = cmd
    try:
        provider = DexterProvider()
        frame = SyntheticFrameSource(320, 200).grab(0)
        timings = []
        for _ in range(reps):
            t0 = time.perf_counter()
            acts = provider.plan("click at 42,77", frame, [])
            timings.append((time.perf_counter() - t0) * 1000)
            if not any(a.kind == "click" for a in acts):
                raise RuntimeError(
                    f"dexter bridge returned no click action: {acts!r}")
        return round(statistics.median(timings), 3)
    finally:
        if saved is None:
            os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
        else:
            os.environ["OPENSKYDIVE_DEXTER_CMD"] = saved


def run_benchmark(grab_reps: int = 20, include_http: bool = True) -> dict:
    src = SyntheticFrameSource(320, 200)
    timings = []
    for seq in range(grab_reps):
        t0 = time.perf_counter()
        src.grab(seq)
        timings.append((time.perf_counter() - t0) * 1000)

    tasks = []
    for name, instruction, expected in TASKS:
        session = _session()
        t0 = time.perf_counter()
        result = session.run_instruction(instruction)
        elapsed = time.perf_counter() - t0
        kinds = set(_kinds(result.executed))
        tasks.append({
            "name": name, "instruction": instruction,
            "passed": expected <= kinds, "elapsed_s": round(elapsed, 3),
            "executed": result.executed, "denied": result.denied,
            "blocked": result.blocked,
            "step_median_ms": _step_median_ms(result),
            "frames_consumed": result.frames_consumed,
        })

    name, instruction = RISKY_TASK
    session = _session()
    t0 = time.perf_counter()
    result = session.run_instruction(instruction)
    tasks.append({
        "name": name, "instruction": instruction,
        "passed": len(result.denied) == 1 and not result.executed,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "executed": result.executed, "denied": result.denied,
        "blocked": result.blocked, "step_median_ms": _step_median_ms(result),
        "frames_consumed": result.frames_consumed,
    })

    return {
        "frame_grab_median_ms": round(statistics.median(timings), 3),
        "frame_grab_reps": grab_reps,
        "frame_size": "320x200",
        "tasks": tasks,
        "all_passed": all(t["passed"] for t in tasks),
        "http_plan_median_ms": (measure_fixture_http_latency()
                                  if include_http else None),
        "dexter_bridge_median_ms": (measure_dexter_bridge_latency()
                                      if include_http else None),
    }


def run_live_benchmark() -> dict:
    """Real X11 desktop tasks: capture, then type echo-proofs into a
    real xterm via our X11 backend and verify the files. Needs a live
    DISPLAY with xdotool/scrot/xterm (e.g. under Xvfb); raises
    BackendUnavailable with a precise reason otherwise."""
    import os
    import subprocess
    import tempfile

    from .actions import Action
    from .frames import resolve_frame_source
    from .input_backends import ActionExecutor, resolve_input_backend

    frame_src, _ = resolve_frame_source("x11")
    backend, _ = resolve_input_backend("x11")
    ex = ActionExecutor(backend, cursor_speed=4.0)
    tasks = []
    t0 = time.perf_counter()
    frame = frame_src.grab(0)
    magic = b"\x89PNG\r\n\x1a\n"
    tasks.append({
        "name": "capture-png",
        "passed": bool(frame.encoded and frame.encoded.startswith(magic)),
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "detail": f"{len(frame.encoded or b'')} bytes",
    })
    term = None
    try:
        term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
        time.sleep(2.5)
        with tempfile.TemporaryDirectory() as d:
            for name, word in (("type-echo-proof", "openskydive-live"),
                               ("type-second-task", "second-task-ok")):
                proof = os.path.join(d, name + ".txt")
                t0 = time.perf_counter()
                ex.execute(Action("click", {"x": 200, "y": 150}))
                ex.execute(Action("type",
                                  {"text": f"echo {word} > {proof}"}))
                ex.execute(Action("key", {"keys": ["Return"]}))
                ok = False
                deadline = time.time() + 6
                while time.time() < deadline:
                    if os.path.exists(proof) and open(proof).read().strip() == word:
                        ok = True
                        break
                    time.sleep(0.25)
                tasks.append({
                    "name": name, "passed": ok,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "detail": word if ok else "proof missing/mismatch",
                })
        t0 = time.perf_counter()
        frame2 = frame_src.grab(1)
        differs = frame2.encoded != frame.encoded
        tasks.append({
            "name": "capture-after-typing",
            "passed": bool(frame2.encoded
                           and frame2.encoded.startswith(magic) and differs),
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "detail": f"{len(frame2.encoded or b'')} bytes differs={differs}",
        })
    finally:
        if term is not None:
            term.terminate()
    return {"mode": "live-x11", "tasks": tasks,
            "all_passed": all(t["passed"] for t in tasks)}


def run_live_wayland_benchmark() -> dict:
    """Real Wayland tasks under a wlroots compositor (e.g. headless sway):
    grim capture, type an echo-proof into foot via the wtype virtual
    keyboard, capture-after-typing. Raises BackendUnavailable when the
    compositor/tools are unavailable."""
    import os
    import subprocess
    import tempfile

    from .frames import resolve_frame_source
    from .input_backends import resolve_input_backend

    frame_src, _ = resolve_frame_source("wayland")
    backend, _ = resolve_input_backend("wayland")
    tasks = []
    magic = b"\x89PNG\r\n\x1a\n"
    t0 = time.perf_counter()
    frame = frame_src.grab(0)
    tasks.append({
        "name": "capture-png",
        "passed": bool(frame.encoded and frame.encoded.startswith(magic)),
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "detail": f"{len(frame.encoded or b'')} bytes",
    })
    foot = None
    try:
        foot = subprocess.Popen(["foot"])
        time.sleep(5.0)  # foot shell needs time to map+focus (manual proof used ~6s)
        with tempfile.TemporaryDirectory() as d:
            proof = os.path.join(d, "wayland-proof.txt")
            t0 = time.perf_counter()
            # Newline-terminated stdin typing is the manually proven path
            # (separate Return press raced foot focus in the first run).
            backend.type_text(f"echo wayland-live > {proof}\n")
            backend.press_key(("Return",))
            ok = False
            deadline = time.time() + 8
            while time.time() < deadline:
                if os.path.exists(proof) and open(proof).read().strip() == "wayland-live":
                    ok = True
                    break
                time.sleep(0.25)
            tasks.append({
                "name": "type-echo-proof", "passed": ok,
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "detail": "wayland-live" if ok else "proof missing/mismatch",
            })
        t0 = time.perf_counter()
        frame2 = frame_src.grab(1)
        differs = frame2.encoded != frame.encoded
        tasks.append({
            "name": "capture-after-typing",
            "passed": bool(frame2.encoded
                           and frame2.encoded.startswith(magic) and differs),
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "detail": f"{len(frame2.encoded or b'')} bytes differs={differs}",
        })
    finally:
        if foot is not None:
            foot.terminate()
    return {"mode": "live-wayland", "tasks": tasks,
            "all_passed": all(t["passed"] for t in tasks)}


def run_live_session_benchmark() -> dict:
    """Live AgentSession latency over the portal path (portal perceive
    -> wlvirtual type into foot -> portal re-perceive). Needs the full
    sway+pipewire+wireplumber+portal backend stack running (see the
    gated live tests); raises BackendUnavailable otherwise."""
    import os
    import subprocess
    import tempfile

    from .input_backends import WaylandInputBackend
    from .portal import PortalFrameSource
    from .providers import MockProvider
    from .safety import SafetyGuard
    from .session import AgentSession, SessionConfig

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
            t0 = time.perf_counter()
            result = session.run_instruction(
                f"type echo portal-bench > {proof}")
            elapsed = time.perf_counter() - t0
            deadline = time.time() + 8
            while time.time() < deadline and not os.path.exists(proof):
                time.sleep(0.25)
            ok = (os.path.exists(proof)
                  and open(proof).read().strip() == "portal-bench")
            return {"mode": "live-session",
                    "passed": bool(ok and result.executed),
                    "elapsed_s": round(elapsed, 3),
                    "step_median_ms": _step_median_ms(result),
                    "frames_consumed": result.frames_consumed,
                    "executed": result.executed}
        finally:
            src.close()
            foot.terminate()


def run_live_portal_http_session_benchmark() -> dict:
    """Live AgentSession latency over the portal path driven by a
    real-socket fixture HTTP provider (portal perceive -> HTTP plan
    -> wlvirtual type into foot -> portal re-perceive). Needs the
    full sway+pipewire+wireplumber+portal backend stack."""
    import os
    import socket
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    from .input_backends import WaylandInputBackend
    from .portal import PortalFrameSource
    from .providers import OpenAICompatibleProvider
    from .safety import SafetyGuard
    from .session import AgentSession, SessionConfig

    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "mock_openai_server.py"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = subprocess.Popen(
        [sys.executable, str(script), "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            return {"mode": "live-portal-http-session", "passed": False,
                    "elapsed_s": 0.0, "step_median_ms": None,
                    "frames_consumed": 0, "executed": []}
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
                                     first_frame_timeout=60.0, max_steps=3))
            try:
                time.sleep(3.0)
                t0 = time.perf_counter()
                result = session.run_instruction(
                    f"type echo bench-http > {proof}")
                elapsed = time.perf_counter() - t0
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                ok = (os.path.exists(proof)
                      and open(proof).read().strip() == "bench-http")
                return {"mode": "live-portal-http-session",
                        "passed": bool(ok and result.executed),
                        "elapsed_s": round(elapsed, 3),
                        "step_median_ms": _step_median_ms(result),
                        "frames_consumed": result.frames_consumed,
                        "executed": result.executed}
            finally:
                src.close()
                foot.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except Exception:
            server.kill()


def run_live_x11_session_benchmark() -> dict:
    """Live AgentSession latency over the X11 path (xlib capture ->
    xdotool type into xterm -> re-perceive). Needs DISPLAY with
    xdotool + xterm; raises BackendUnavailable otherwise."""
    import os
    import subprocess
    import tempfile

    from .frames import resolve_frame_source
    from .input_backends import resolve_input_backend
    from .providers import MockProvider
    from .safety import SafetyGuard
    from .session import AgentSession, SessionConfig

    frame_src, _ = resolve_frame_source("x11")
    backend, _ = resolve_input_backend("x11")
    with tempfile.TemporaryDirectory() as d:
        proof = os.path.join(d, "proof.txt")
        term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
        session = AgentSession(
            frame_src, backend, MockProvider(),
            guard=SafetyGuard(), overlay=None,
            config=SessionConfig(fps=1, frame_wait_timeout=2.0,
                                 first_frame_timeout=10.0))
        try:
            time.sleep(3.0)
            t0 = time.perf_counter()
            result = session.run_instruction(f"type echo x11-bench > {proof}")
            elapsed = time.perf_counter() - t0
            deadline = time.time() + 8
            while time.time() < deadline and not os.path.exists(proof):
                time.sleep(0.25)
            ok = (os.path.exists(proof)
                  and open(proof).read().strip() == "x11-bench")
            return {"mode": "live-x11-session",
                    "passed": bool(ok and result.executed),
                    "elapsed_s": round(elapsed, 3),
                    "step_median_ms": _step_median_ms(result),
                    "frames_consumed": result.frames_consumed,
                    "executed": result.executed}
        finally:
            term.terminate()


def run_live_x11_http_session_benchmark() -> dict:
    """Live AgentSession latency over the X11 path driven by a
    real-socket fixture HTTP provider (xlib capture -> HTTP plan ->
    xdotool type into xterm -> re-perceive). Needs DISPLAY with
    xdotool + xterm; raises BackendUnavailable otherwise."""
    import os
    import socket
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    from .frames import resolve_frame_source
    from .input_backends import resolve_input_backend
    from .providers import OpenAICompatibleProvider
    from .safety import SafetyGuard
    from .session import AgentSession, SessionConfig

    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "mock_openai_server.py"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = subprocess.Popen(
        [sys.executable, str(script), "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            return {"mode": "live-x11-http-session", "passed": False,
                    "elapsed_s": 0.0, "step_median_ms": None,
                    "frames_consumed": 0, "executed": []}
        frame_src, _ = resolve_frame_source("x11")
        backend, _ = resolve_input_backend("x11")
        with tempfile.TemporaryDirectory() as d:
            proof = os.path.join(d, "proof.txt")
            term = subprocess.Popen(["xterm", "-geometry", "80x24+50+50"])
            provider = OpenAICompatibleProvider(
                "test-key", base_url=f"http://127.0.0.1:{port}/v1")
            session = AgentSession(
                frame_src, backend, provider,
                guard=SafetyGuard(), overlay=None,
                config=SessionConfig(fps=1, frame_wait_timeout=2.0,
                                     first_frame_timeout=10.0, max_steps=3))
            try:
                time.sleep(3.0)
                t0 = time.perf_counter()
                result = session.run_instruction(
                    f"type echo x11-http > {proof}")
                elapsed = time.perf_counter() - t0
                deadline = time.time() + 8
                while time.time() < deadline and not os.path.exists(proof):
                    time.sleep(0.25)
                ok = (os.path.exists(proof)
                      and open(proof).read().strip() == "x11-http")
                return {"mode": "live-x11-http-session",
                        "passed": bool(ok and result.executed),
                        "elapsed_s": round(elapsed, 3),
                        "step_median_ms": _step_median_ms(result),
                        "frames_consumed": result.frames_consumed,
                        "executed": result.executed}
            finally:
                term.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except Exception:
            server.kill()


def run_fallback_session_benchmark() -> dict:
    """Full AgentSession loop through FallbackProvider whose primary
    HTTP provider always fails (mock last-resort executes)."""
    from .providers import (FallbackProvider, MockProvider,
                            OpenAICompatibleProvider, ProviderError)

    def boom(payload):
        raise ProviderError("fixture provider down")

    provider = FallbackProvider([
        OpenAICompatibleProvider("k", transport=boom), MockProvider()])
    backend = SyntheticInputBackend()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05, max_steps=3))
    t0 = time.perf_counter()
    result = session.run_instruction("click at 100, 80")
    elapsed = time.perf_counter() - t0
    ok = any(a.kind == "click" for a in backend.executed)
    return {"mode": "fallback-session",
            "passed": bool(ok and result.executed),
            "elapsed_s": round(elapsed, 3),
            "step_median_ms": _step_median_ms(result),
            "frames_consumed": result.frames_consumed,
            "executed": result.executed}


def format_fallback_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive fallback-session benchmark ({report['mode']})",
        f"{verdict} fallback-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def run_realtime_session_benchmark() -> dict:
    """Audio-step session through RealtimeAudioProvider with an
    in-process fake transport (function-call click response)."""
    from .providers import RealtimeAudioProvider

    def transport(events):
        return [{"type": "response.output_item.added",
                 "item": {"type": "function_call", "name": "click",
                          "arguments": '{"kind":"click","x":7,"y":8}'}}]

    provider = RealtimeAudioProvider(transport=transport)
    backend = SyntheticInputBackend()
    session = AgentSession(
        SyntheticFrameSource(320, 200), backend, provider,
        guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))
    t0 = time.perf_counter()
    result = session.run_audio_instruction([b"\x01\x02"])
    elapsed = time.perf_counter() - t0
    ok = any(a.kind == "click" and a.args.get("x") == 7
             and a.args.get("y") == 8 for a in backend.executed)
    return {"mode": "realtime-session",
            "passed": bool(ok and result.executed),
            "elapsed_s": round(elapsed, 3),
            "step_median_ms": _step_median_ms(result),
            "frames_consumed": result.frames_consumed,
            "executed": result.executed}


def format_realtime_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive realtime-session benchmark ({report['mode']})",
        f"{verdict} realtime-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def run_dexter_session_benchmark() -> dict:
    """Full AgentSession loop through DexterProvider over the shipped
    dexter_bridge subprocess (simulated manipulator gestures)."""
    import os
    import sys
    from pathlib import Path

    from .providers import DexterProvider

    root = Path(__file__).resolve().parent.parent
    bridge = root / "scripts" / "dexter_bridge.py"
    prev = os.environ.get("OPENSKYDIVE_DEXTER_CMD")
    os.environ["OPENSKYDIVE_DEXTER_CMD"] = f"{sys.executable} {bridge}"
    try:
        provider = DexterProvider()
        backend = SyntheticInputBackend()
        session = AgentSession(
            SyntheticFrameSource(320, 200), backend, provider,
            guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05,
                                 max_steps=3))
        t0 = time.perf_counter()
        result = session.run_instruction("click at 100, 80")
        elapsed = time.perf_counter() - t0
        ok = any(a.kind in ("move", "click") and a.args.get("x") == 100
                 and a.args.get("y") == 80 for a in backend.executed)
        return {"mode": "dexter-session",
                "passed": bool(ok and result.executed),
                "elapsed_s": round(elapsed, 3),
                "step_median_ms": _step_median_ms(result),
                "frames_consumed": result.frames_consumed,
                "executed": result.executed}
    finally:
        if prev is None:
            os.environ.pop("OPENSKYDIVE_DEXTER_CMD", None)
        else:
            os.environ["OPENSKYDIVE_DEXTER_CMD"] = prev


def format_dexter_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive dexter-session benchmark ({report['mode']})",
        f"{verdict} dexter-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def format_live_x11_http_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive LIVE X11 HTTP-session benchmark ({report['mode']})",
        f"{verdict} x11-http-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def format_live_x11_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive LIVE X11 session benchmark ({report['mode']})",
        f"{verdict} x11-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def format_live_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive LIVE session benchmark ({report['mode']})",
        f"{verdict} portal-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def format_live_portal_http_session_report(report: dict) -> str:
    verdict = "PASS" if report["passed"] else "FAIL"
    return "\n".join([
        f"OpenSkydive LIVE portal HTTP-session benchmark ({report['mode']})",
        f"{verdict} portal-http-session-loop: elapsed={report['elapsed_s']}s "
        f"step_median={report['step_median_ms']}ms "
        f"frames={report['frames_consumed']} executed={report['executed']}",
        f"ALL PASS: {report['passed']}",
    ])


def format_live_report(report: dict) -> str:
    lines = [f"OpenSkydive LIVE X11 benchmark ({report['mode']})"]
    for t in report["tasks"]:
        verdict = "PASS" if t["passed"] else "FAIL"
        lines.append(f"{verdict} {t['name']}: elapsed={t['elapsed_s']}s "
                     f"detail={t['detail']}")
    lines.append(f"ALL PASS: {report['all_passed']}")
    return "\n".join(lines)


# Reaction targets transcribed from OpenAI's published Skydive
# evaluation video (60 s dot-click runs): reaction = appear→click.
# Ours are a local pipeline measurement (mock-class planner), NOT a
# model-speed claim — see run_reaction_benchmark().
REACTION_TARGETS = {
    "chatgpt_computer_use": {"median_ms": 4656, "clicks_per_minute": 12.0},
    "skydive_default": {"median_ms": 278, "clicks_per_minute": 210},
    "skydive_fastest": {"median_ms": 178, "clicks_per_minute": 322},
}


def _find_white_box_centroid(frame) -> tuple[int, int] | None:
    """Centroid of pure-white pixels (the synthetic moving box is the
    only pure-white region in SyntheticFrameSource frames)."""
    px = frame.pixels
    if not px or not frame.width or not frame.height:
        return None
    sx = sy = n = 0
    w = frame.width
    for i in range(0, len(px) - 2, 3):
        if px[i] == 255 and px[i + 1] == 255 and px[i + 2] == 255:
            p = i // 3
            sx += p % w
            sy += p // w
            n += 1
    if not n:
        return None
    return (sx // n, sy // n)


class DotReactionProvider:
    """Reaction-test planner: click the moving box's centroid each
    step, `clicks` times, then planner-done. Stands in for a vision
    model at zero inference latency so the harness measures the
    local perceive→plan→act pipeline (grab + pacing + session loop)."""

    name = "dot-reaction"

    def __init__(self, clicks: int = 20):
        self.remaining = clicks

    def plan(self, instruction, frame, history):
        if self.remaining <= 0:
            return []
        centre = _find_white_box_centroid(frame)
        if centre is None:
            return []
        self.remaining -= 1
        return [Action("click", {"x": centre[0], "y": centre[1]}, self.name)]

    def plan_stream(self, instruction, frames, history):
        if not frames:
            return []
        return self.plan(instruction, frames[-1], history)


def run_reaction_benchmark(clicks: int = 20, cursor_speed: float = 1.0,
                           fps: float = 50.0) -> dict:
    """Dot-reaction measurement in the eval video's units: per click,
    perceived(frame ts)→executed(ts) from session events. Local
    pipeline only (zero-latency pixel-scan planner, synthetic source,
    executor pacing included) — comparable in shape to OpenAI's
    278 ms (Default) / 178 ms (Fastest) model-reaction numbers, not
    a claim of matching model latency."""
    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        DotReactionProvider(clicks), guard=SafetyGuard(),
        overlay=HeadlessOverlay(),
        config=SessionConfig(fps=fps, cursor_speed=cursor_speed,
                             frame_wait_timeout=0.05,
                             max_steps=clicks + 2))
    result = session.run_instruction("click the moving box")
    reactions_ms = []
    last_perceived_ts = None
    for ev in result.events:
        if ev.kind == "perceived":
            last_perceived_ts = ev.ts
        elif ev.kind == "executed" and last_perceived_ts is not None:
            reactions_ms.append(round((ev.ts - last_perceived_ts) * 1000, 2))
            last_perceived_ts = None
    median_ms = (round(statistics.median(reactions_ms), 2)
                 if reactions_ms else None)
    return {
        "clicks": len(reactions_ms),
        "requested_clicks": clicks,
        "median_reaction_ms": median_ms,
        "min_reaction_ms": min(reactions_ms) if reactions_ms else None,
        "max_reaction_ms": max(reactions_ms) if reactions_ms else None,
        "clicks_per_minute": (round(60000.0 / median_ms, 1)
                              if median_ms else None),
        "cursor_speed": cursor_speed,
        "fps": fps,
        "targets": {k: dict(v) for k, v in REACTION_TARGETS.items()},
        "passed": len(reactions_ms) >= clicks,
        "note": ("local pipeline only (pixel-scan planner, synthetic "
                 "source); targets are OpenAI eval-video model numbers"),
    }


def format_reaction_report(report: dict) -> str:
    lines = [
        "OpenSkydive reaction benchmark (synthetic dot, local pipeline)",
        f"clicks: {report['clicks']}/{report['requested_clicks']} "
        f"median reaction: {report['median_reaction_ms']} ms "
        f"(min {report['min_reaction_ms']} / max {report['max_reaction_ms']})",
        f"rate: {report['clicks_per_minute']} clicks/min "
        f"(cursor_speed={report['cursor_speed']}, fps={report['fps']})",
        "OpenAI eval-video targets (for shape comparison only): "
        f"ChatGPT Computer Use {REACTION_TARGETS['chatgpt_computer_use']['median_ms']} ms / "
        f"{REACTION_TARGETS['chatgpt_computer_use']['clicks_per_minute']} clicks/min; "
        f"Skydive Default {REACTION_TARGETS['skydive_default']['median_ms']} ms / "
        f"{REACTION_TARGETS['skydive_default']['clicks_per_minute']} clicks/min; "
        f"Skydive Fastest {REACTION_TARGETS['skydive_fastest']['median_ms']} ms / "
        f"{REACTION_TARGETS['skydive_fastest']['clicks_per_minute']} clicks/min",
        f"note: {report['note']}",
        f"ALL PASS: {report['passed']}",
    ]
    return "\n".join(lines)


def format_report(report: dict) -> str:
    lines = [
        "OpenSkydive local benchmark (synthetic desktop, mock planner)",
        f"frame grab median: {report['frame_grab_median_ms']} ms "
        f"({report['frame_grab_reps']} reps, {report['frame_size']})",
    ]
    if report.get("http_plan_median_ms") is not None:
        lines.append(f"fixture HTTP plan median: {report['http_plan_median_ms']} ms "
                     "(localhost mock_openai_server, real socket)")
    if report.get("dexter_bridge_median_ms") is not None:
        lines.append(f"dexter bridge plan median: {report['dexter_bridge_median_ms']} ms "
                     "(simulated bridge subprocess)")
    for t in report["tasks"]:
        verdict = "PASS" if t["passed"] else "FAIL"
        lines.append(
            f"{verdict} {t['name']}: elapsed={t['elapsed_s']}s "
            f"step_median={t['step_median_ms']}ms "
            f"frames={t['frames_consumed']} executed={t['executed']}"
            + (f" denied={t['denied']}" if t["denied"] else ""))
    lines.append(f"ALL PASS: {report['all_passed']}")
    return "\n".join(lines)
