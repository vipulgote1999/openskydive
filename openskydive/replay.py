"""Replay recorded events-json sessions on the synthetic backend.

Events files written by `--events-json` contain, per result, the
instruction and the executed/overlay action descriptions. Replaying
re-runs the instructions through one synthetic+mock session per
recording (preserving sequential session state such as the last scroll
for ``again``) and compares the executed/overlay action descriptions —
a deterministic regression check for planner/session changes
(real-backend recordings will usually diverge at the first
provider-decision difference, which is exactly what the comparison
surfaces).
"""
from __future__ import annotations

import json
import math
import warnings

from .frames import SyntheticFrameSource
from .input_backends import SyntheticInputBackend
from .overlay import HeadlessOverlay
from .providers import MockProvider
from .safety import SafetyGuard
from .session import AgentSession, SessionConfig

_STRING_FIELDS = ("kind", "action", "text", "instruction", "input_mode")


class ReplayError(ValueError):
    """Malformed or unreadable replay recording.

    Carries the offending ``path`` and ``line`` (1-based, when known) so
    callers and the CLI script can print a readable ``path:line: message``
    diagnostic. ``prior_records`` holds records decoded before the error
    (useful for preserving completed results before a truncated tail);
    ``trailing`` is true when the error is on the last non-blank line.
    """

    def __init__(self, message, *, path=None, line=None, prior_records=None,
                 trailing=None):
        self.message = message
        self.path = None if path is None else str(path)
        self.line = line
        self.prior_records = list(prior_records) if prior_records else []
        self.trailing = trailing
        if self.path is not None and line is not None:
            text = f"{self.path}:{line}: {message}"
        elif self.path is not None:
            text = f"{self.path}: {message}"
        elif line is not None:
            text = f"line {line}: {message}"
        else:
            text = message
        super().__init__(text)


def _check_finite_action_args(value, fail, trail="action_args") -> None:
    """Reject NaN/Infinity anywhere inside action_args (json.loads accepts
    them by default, and they are not valid JSON/action parameters)."""
    if isinstance(value, dict):
        for key, item in value.items():
            _check_finite_action_args(item, fail, f"{trail}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_finite_action_args(item, fail, f"{trail}[{idx}]")
    elif isinstance(value, float) and not math.isfinite(value):
        fail(f"{trail!r} contains a non-finite number "
             f"({type(value).__name__})")


def _validate_record(rec, *, path, line, prior_records, trailing) -> None:
    def fail(message):
        raise ReplayError(
            message, path=path, line=line, prior_records=prior_records,
            trailing=trailing)

    if not isinstance(rec, dict):
        fail(f"record must be a JSON object, got {type(rec).__name__}")
    for field in _STRING_FIELDS:
        if field not in rec:
            continue
        value = rec[field]
        if value is not None and not isinstance(value, str):
            fail(f"{field!r} must be a string, got {type(value).__name__}")
    if "result_index" in rec:
        value = rec["result_index"]
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int):
                fail("'result_index' must be an integer >= 0, "
                     f"got {type(value).__name__}")
            if value < 0:
                fail(f"'result_index' must be >= 0, got {value}")
    if "ts" in rec:
        value = rec["ts"]
        if value is not None:
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))):
                fail("'ts' must be a finite number or null, "
                     f"got {type(value).__name__}")
            if not math.isfinite(value):
                fail("'ts' must be a finite number or null, "
                     f"got non-finite {type(value).__name__}")
    if "action_args" in rec:
        value = rec["action_args"]
        if value is not None and not isinstance(value, dict):
            fail("'action_args' must be an object or null, "
                 f"got {type(value).__name__}")
        if value is not None:
            _check_finite_action_args(value, fail)


def _read_records(path, *, partial: bool = False):
    path_str = str(path)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError as exc:
        raise ReplayError("file not found", path=path_str) from exc
    except PermissionError as exc:
        raise ReplayError("permission denied", path=path_str) from exc
    except IsADirectoryError as exc:
        raise ReplayError(
            "is a directory, expected an events JSONL file",
            path=path_str) from exc
    except UnicodeDecodeError as exc:
        raise ReplayError(
            f"cannot decode file as UTF-8: {exc}", path=path_str) from exc
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise ReplayError(f"cannot read file: {detail}", path=path_str) from exc
    except ValueError as exc:
        raise ReplayError(f"invalid path: {exc}", path=path_str) from exc

    nonblank = [(lineno, line)
                for lineno, line in enumerate(lines, 1) if line.strip()]
    records: list[dict] = []
    skipped = None
    for pos, (lineno, line) in enumerate(nonblank):
        trailing = pos == len(nonblank) - 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            err = ReplayError(
                f"invalid JSON: {exc.msg} (column {exc.colno})",
                path=path_str, line=lineno, prior_records=records,
                trailing=trailing)
            if partial and trailing and records:
                skipped = str(err)
                break
            raise err from exc
        try:
            _validate_record(rec, path=path_str, line=lineno,
                             prior_records=records, trailing=trailing)
        except ReplayError as exc:
            if partial and trailing and records:
                skipped = str(exc)
                break
            raise
        records.append(rec)
    return records, skipped


def load_records(path, *, partial: bool = False) -> list[dict]:
    records, skipped = _read_records(path, partial=partial)
    if skipped is not None:
        warnings.warn(
            f"{skipped} — skipping truncated trailing record",
            UserWarning, stacklevel=2)
    return records


def group_instructions(records: list[dict]) -> list[dict]:
    groups: list[dict] = []
    by_index: dict[int, dict] = {}

    def field(rec, name, default):
        value = rec.get(name, default)
        return default if value is None else value

    def new_group(rec) -> dict:
        group = {"instruction": field(rec, "instruction", ""),
                 "input_mode": field(rec, "input_mode", "text"),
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
              and groups[-1]["instruction"] == field(rec, "instruction", "")
              and groups[-1]["input_mode"] == field(
                  rec, "input_mode", "text")):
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


def replay_events(path, *, partial: bool = True) -> list[dict]:
    path_str = str(path)
    records, skipped = _read_records(path, partial=partial)
    if skipped is not None:
        warnings.warn(
            f"{skipped} — skipping truncated trailing record",
            UserWarning, stacklevel=2)
    if not records:
        raise ReplayError("recording contains no records", path=path_str)
    results = []
    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))
    for group in group_instructions(records):
        # Reuse one session so sequential instant-command state (e.g.
        # scroll -> again) is preserved across instructions, while
        # resetting per-instruction planner/steering state that should
        # not leak between independent recorded instructions.
        session.history.clear()
        session.conversation.clear()
        session.events.clear()
        session._steer_queue.clear()
        session._steer_applied = 0
        session._stop.clear()
        session._resume.set()
        session.state = "idle"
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
    if not results:
        lines.append("ERROR no records to replay")
        lines.append("ALL MATCHED: False")
        return "\n".join(lines)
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
