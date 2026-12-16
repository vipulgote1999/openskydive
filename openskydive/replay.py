"""Replay recorded events-json sessions on the synthetic backend.

Events files written by `--events-json` contain, per result, the
instruction and the executed/overlay action descriptions. Replaying
re-runs each instruction through a fresh synthetic+mock session and
compares the executed/overlay action descriptions — a deterministic
regression check for planner/session changes (real-backend recordings
will usually diverge at the first provider-decision difference,
which is exactly what the comparison surfaces).
"""
from __future__ import annotations

import json

from .frames import SyntheticFrameSource
from .input_backends import SyntheticInputBackend
from .overlay import HeadlessOverlay
from .providers import MockProvider
from .safety import SafetyGuard
from .session import AgentSession, SessionConfig


def load_records(path) -> list[dict]:
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def group_instructions(records: list[dict]) -> list[dict]:
    groups: list[dict] = []
    by_index: dict[int, dict] = {}

    def new_group(rec) -> dict:
        group = {"instruction": rec.get("instruction", ""),
                 "input_mode": rec.get("input_mode", "text"),
                 "actions": [], "actions_args": [],
                 "denied": [], "blocked": [],
                 "denied_args": [], "blocked_args": []}
        groups.append(group)
        return group

    for rec in records:
        idx = rec.get("result_index")
        if idx is not None:
            if idx not in by_index:
                by_index[idx] = new_group(rec)
            group = by_index[idx]
        elif (groups
              and groups[-1]["instruction"] == rec.get("instruction", "")
              and groups[-1]["input_mode"] == rec.get("input_mode", "text")):
            group = groups[-1]
        else:
            group = new_group(rec)
        if rec.get("kind") in ("executed", "overlay") and rec.get("action"):
            group["actions"].append(rec["action"])
            if "action_args" in rec:
                group["actions_args"].append(rec.get("action_args"))
        elif rec.get("kind") == "denied-risky" and rec.get("action"):
            group["denied"].append(rec["action"])
            if "action_args" in rec:
                group["denied_args"].append(rec.get("action_args"))
        elif rec.get("kind") == "blocked" and rec.get("action"):
            group["blocked"].append(rec["action"])
            if "action_args" in rec:
                group["blocked_args"].append(rec.get("action_args"))
    return groups


def replay_events(path) -> list[dict]:
    results = []
    for group in group_instructions(load_records(path)):
        session = AgentSession(
            SyntheticFrameSource(320, 200), SyntheticInputBackend(),
            MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
            config=SessionConfig(fps=50, frame_wait_timeout=0.05))
        result = session.run_instruction(
            group["instruction"], input_mode=group["input_mode"] or "text")
        replayed = [ev.action for ev in result.events
                    if ev.kind in ("executed", "overlay") and ev.action]
        replayed_args = [ev.args for ev in result.events
                         if ev.kind in ("executed", "overlay") and ev.action]
        replayed_denied_args = [ev.args for ev in result.events
                                if ev.kind == "denied-risky" and ev.action]
        replayed_blocked_args = [ev.args for ev in result.events
                                 if ev.kind == "blocked" and ev.action]
        results.append({
            "instruction": group["instruction"],
            "input_mode": group["input_mode"],
            "recorded": group["actions"],
            "replayed": replayed,
            "matched": (replayed == group["actions"]
                          and result.denied == group["denied"]
                          and result.blocked == group["blocked"]
                          and (not group["actions_args"]
                               or replayed_args == group["actions_args"])
                          and (not group["denied_args"]
                               or replayed_denied_args == group["denied_args"])
                          and (not group["blocked_args"]
                               or replayed_blocked_args == group["blocked_args"])),
            "recorded_args": group["actions_args"],
            "replayed_args": replayed_args,
            "recorded_denied_args": group["denied_args"],
            "recorded_blocked_args": group["blocked_args"],
            "replayed_denied_args": replayed_denied_args,
            "replayed_blocked_args": replayed_blocked_args,
            "recorded_denied": group["denied"],
            "recorded_blocked": group["blocked"],
            "denied": result.denied,
            "blocked": result.blocked,
        })
    return results


def format_replay(results: list[dict]) -> str:
    lines = [f"REPLAY {len(results)} instruction(s)"]
    for r in results:
        verdict = "PASS" if r["matched"] else "FAIL"
        lines.append(
            f"{verdict} [{r['input_mode']}] {r['instruction']!r} "
            f"recorded={r['recorded']} replayed={r['replayed']} "
            f"denied={r.get('recorded_denied', [])} "
            f"blocked={r.get('recorded_blocked', [])} "
            f"args_recorded={r.get('recorded_args', [])} "
            f"args_replayed={r.get('replayed_args', [])} "
            f"denied_args={r.get('recorded_denied_args', [])} "
            f"blocked_args={r.get('recorded_blocked_args', [])}")
    lines.append(f"ALL MATCHED: {all(r['matched'] for r in results)}")
    return "\n".join(lines)
