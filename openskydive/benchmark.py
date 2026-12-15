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

from .frames import SyntheticFrameSource
from .input_backends import SyntheticInputBackend
from .overlay import HeadlessOverlay
from .providers import MockProvider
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


def run_benchmark(grab_reps: int = 20) -> dict:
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
    }


def format_report(report: dict) -> str:
    lines = [
        "OpenSkydive local benchmark (synthetic desktop, mock planner)",
        f"frame grab median: {report['frame_grab_median_ms']} ms "
        f"({report['frame_grab_reps']} reps, {report['frame_size']})",
    ]
    for t in report["tasks"]:
        verdict = "PASS" if t["passed"] else "FAIL"
        lines.append(
            f"{verdict} {t['name']}: elapsed={t['elapsed_s']}s "
            f"step_median={t['step_median_ms']}ms "
            f"frames={t['frames_consumed']} executed={t['executed']}"
            + (f" denied={t['denied']}" if t["denied"] else ""))
    lines.append(f"ALL PASS: {report['all_passed']}")
    return "\n".join(lines)
