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
import os
import stat
import time
import warnings

from . import logging_utils as _logging
from .frames import SyntheticFrameSource
from .input_backends import SyntheticInputBackend
from .overlay import HeadlessOverlay
from .providers import MockProvider
from .safety import SafetyGuard
from .session import AgentSession, SessionConfig

_STRING_FIELDS = ("kind", "action", "text", "instruction", "input_mode")


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("replay", event, data or {}, level=level)
    except Exception:
        pass


def _instruction_data(instruction: object) -> dict:
    if not isinstance(instruction, str):
        return {"instruction_type": type(instruction).__name__}
    data: dict = {"instruction_chars": len(instruction)}
    if _logging.bodies_enabled() and len(instruction) <= 2000:
        data["instruction"] = instruction
    return data


def _action_kinds(values: list) -> list[str]:
    kinds: list[str] = []
    for value in values:
        try:
            kinds.append(str(value).split(" ", 1)[0])
        except Exception:
            kinds.append("?")
    return kinds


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
    _log("load_start", {"path": path_str, "partial": bool(partial)}, level="DEBUG")
    try:
        # Reject directories, FIFOs, devices, sockets etc. before opening:
        # reading a device such as /dev/zero can exhaust memory and opening a
        # FIFO with no writer blocks indefinitely.
        info = os.stat(path)
        if stat.S_ISDIR(info.st_mode):
            _log("load_failed", {"path": path_str, "partial": bool(partial),
                                 "reason": "is_directory"},
                 level="WARNING")
            raise ReplayError(
                "is a directory, expected an events JSONL file",
                path=path_str)
        if not stat.S_ISREG(info.st_mode):
            _log("load_failed", {"path": path_str, "partial": bool(partial),
                                 "reason": "not_regular"},
                 level="WARNING")
            raise ReplayError(
                "not a regular file, expected an events JSONL file",
                path=path_str)
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except ReplayError:
        raise
    except FileNotFoundError as exc:
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "file_not_found",
                             "error": f"{type(exc).__name__}: {exc}"},
             level="WARNING")
        raise ReplayError("file not found", path=path_str) from exc
    except PermissionError as exc:
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "permission_denied",
                             "error": f"{type(exc).__name__}: {exc}"},
             level="WARNING")
        raise ReplayError("permission denied", path=path_str) from exc
    except IsADirectoryError as exc:
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "is_directory",
                             "error": f"{type(exc).__name__}: {exc}"},
             level="WARNING")
        raise ReplayError(
            "is a directory, expected an events JSONL file",
            path=path_str) from exc
    except UnicodeDecodeError as exc:
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "decode_error",
                             "error_type": type(exc).__name__,
                             "error_chars": len(str(exc))},
             level="WARNING")
        raise ReplayError(
            f"cannot decode file as UTF-8: {exc}", path=path_str) from exc
    except OSError as exc:
        detail = exc.strerror or str(exc)
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "os_error",
                             "error_type": type(exc).__name__,
                             "error": f"{type(exc).__name__}: {detail}"},
             level="WARNING")
        raise ReplayError(f"cannot read file: {detail}", path=path_str) from exc
    except ValueError as exc:
        _log("load_failed", {"path": path_str, "partial": bool(partial),
                             "reason": "invalid_path",
                             "error_type": type(exc).__name__},
             level="WARNING")
        raise ReplayError(f"invalid path: {exc}", path=path_str) from exc

    nonblank = [(lineno, line)
                for lineno, line in enumerate(lines, 1) if line.strip()]
    _log("file_read", {"path": path_str, "partial": bool(partial),
                       "line_count": len(lines),
                       "nonblank_count": len(nonblank)}, level="DEBUG")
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
                _log("trailing_skipped", {
                    "path": path_str, "line": lineno, "reason": "invalid_json",
                    "json_error": exc.msg, "column": exc.colno,
                    "prior_record_count": len(records),
                }, level="WARNING")
                break
            _log("invalid_json", {
                "path": path_str, "line": lineno,
                "reason": "invalid_json",
                "json_error": exc.msg,
                "column": exc.colno, "trailing": trailing,
                "prior_record_count": len(records),
                "partial": bool(partial),
            }, level="WARNING")
            raise err from exc
        try:
            _validate_record(rec, path=path_str, line=lineno,
                             prior_records=records, trailing=trailing)
        except ReplayError as exc:
            if partial and trailing and records:
                skipped = str(exc)
                _log("trailing_skipped", {
                    "path": path_str, "line": lineno,
                    "reason": "validation_error",
                    "validation_error": exc.message,
                    "prior_record_count": len(records),
                }, level="WARNING")
                break
            _log("validation_error", {
                "path": path_str, "line": lineno,
                "reason": exc.message, "trailing": trailing,
                "prior_record_count": len(records),
                "partial": bool(partial),
            }, level="WARNING")
            raise
        records.append(rec)
    _log("load_complete", {
        "path": path_str, "partial": bool(partial),
        "record_count": len(records),
        "skipped_trailing": skipped is not None,
    }, level="INFO")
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
    started = time.monotonic()
    _log("replay_start", {"path": path_str, "partial": bool(partial)},
         level="INFO")
    try:
        records, skipped = _read_records(path, partial=partial)
    except ReplayError as exc:
        _log("replay_failed", {
            "path": path_str, "partial": bool(partial),
            "reason": "load_error", "line": exc.line,
            "error": exc.message,
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }, level="WARNING")
        raise
    if skipped is not None:
        warnings.warn(
            f"{skipped} — skipping truncated trailing record",
            UserWarning, stacklevel=2)
    if not records:
        _log("replay_failed", {
            "path": path_str, "partial": bool(partial),
            "reason": "no_records",
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }, level="WARNING")
        raise ReplayError("recording contains no records", path=path_str)
    results = []
    groups = group_instructions(records)
    _log("replay_prepared", {
        "path": path_str, "record_count": len(records),
        "instruction_count": len(groups),
        "truncated_trailing": skipped is not None,
    }, level="DEBUG")
    session = AgentSession(
        SyntheticFrameSource(320, 200), SyntheticInputBackend(),
        MockProvider(), guard=SafetyGuard(), overlay=HeadlessOverlay(),
        config=SessionConfig(fps=50, frame_wait_timeout=0.05))
    for index, group in enumerate(groups):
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
        actions_match = replayed == group["actions"]
        denied_match = result.denied == group["denied"]
        blocked_match = result.blocked == group["blocked"]
        actions_args_match = (
            not group["actions_args"]
            or replayed_args == group["actions_args"])
        denied_args_match = (
            not group["denied_args"]
            or replayed_denied_args == group["denied_args"])
        blocked_args_match = (
            not group["blocked_args"]
            or replayed_blocked_args == group["blocked_args"])
        matched = (
            actions_match
            and denied_match
            and blocked_match
            and actions_args_match
            and denied_args_match
            and blocked_args_match)
        entry = {
            "instruction": group["instruction"],
            "input_mode": group["input_mode"],
            "recorded": group["actions"],
            "replayed": replayed,
            "matched": matched,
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
        }
        results.append(entry)
        mismatches = [
            name for name, ok in (
                ("actions", actions_match),
                ("denied", denied_match),
                ("blocked", blocked_match),
                ("actions_args", actions_args_match),
                ("denied_args", denied_args_match),
                ("blocked_args", blocked_args_match),
            ) if not ok
        ]
        log_data: dict = {
            "index": index,
            "path": path_str,
            "input_mode": group["input_mode"],
            "matched": matched,
            "mismatches": mismatches,
        }
        log_data.update(_instruction_data(group["instruction"]))
        if _logging.bodies_enabled():
            log_data.update({
                "recorded": group["actions"],
                "replayed": replayed,
                "recorded_denied": group["denied"],
                "replayed_denied": result.denied,
                "recorded_blocked": group["blocked"],
                "replayed_blocked": result.blocked,
                "recorded_args": group["actions_args"],
                "replayed_args": replayed_args,
                "recorded_denied_args": group["denied_args"],
                "replayed_denied_args": replayed_denied_args,
                "recorded_blocked_args": group["blocked_args"],
                "replayed_blocked_args": replayed_blocked_args,
            })
        else:
            log_data.update({
                "recorded_count": len(group["actions"]),
                "replayed_count": len(replayed),
                "recorded_kinds": _action_kinds(group["actions"]),
                "replayed_kinds": _action_kinds(replayed),
                "recorded_denied_count": len(group["denied"]),
                "replayed_denied_count": len(result.denied),
                "recorded_blocked_count": len(group["blocked"]),
                "replayed_blocked_count": len(result.blocked),
                "recorded_args_count": len(group["actions_args"]),
                "replayed_args_count": len(replayed_args),
                "recorded_denied_args_count": len(group["denied_args"]),
                "replayed_denied_args_count": len(replayed_denied_args),
                "recorded_blocked_args_count": len(group["blocked_args"]),
                "replayed_blocked_args_count": len(replayed_blocked_args),
            })
        _log("instruction_replayed", log_data,
             level="INFO" if matched else "WARNING")
    matched_count = sum(1 for item in results if item["matched"])
    _log("replay_complete", {
        "path": path_str,
        "partial": bool(partial),
        "instruction_count": len(results),
        "matched_count": matched_count,
        "mismatched_count": len(results) - matched_count,
        "all_matched": matched_count == len(results),
        "truncated_trailing": skipped is not None,
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
    }, level="INFO" if matched_count == len(results) else "WARNING")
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
