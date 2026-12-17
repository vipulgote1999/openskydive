"""Named routines: sanitized coordinate-free action replays.

Ports Freefall's saved-routine idea to OpenSkydive's action model: a
routine is a verified sequence of safe actions (no raw clicks/coordinates,
no blocked/risky actions, no secrets) stored in an owner-only 0600 JSON
file.  Replaying still passes through SafetyGuard, the normal executor and
the verifier; routines never weaken safety.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

from .actions import Action
from .redact import redact
from .safety import SafetyGuard

FILE_NAME = "routines.json"
VERSION = 1
MAX_STEPS = 40
MAX_ROUTINES = 50
MAX_NAME = 40
MAX_REQUEST = 512
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
_SAFE_KINDS = frozenset({
    "open_url", "open_app", "type", "key", "wait", "activate_window",
    "scroll", "overlay_text", "annotate", "overlay_style", "speak",
})


class RoutineError(ValueError):
    """A routine/step this store refuses to save or replay."""


def default_routines_path(env=None) -> Path:
    env = os.environ if env is None else env
    raw = str(env.get("OPENSKYDIVE_ROUTINES_FILE", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = str(env.get("XDG_STATE_HOME", "") or "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "state"
    return root / "openskydive" / FILE_NAME


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name.strip()):
        raise RoutineError(
            "routine name must be 1-40 letters/digits/._- and start alphanumeric")
    return name.strip()


def _check_request(request: str) -> str:
    text = str(request or "").strip()
    if not text:
        return ""
    if len(text) > MAX_REQUEST or not text.isprintable():
        raise RoutineError("routine request must be <=512 printable characters")
    if redact(text) != text:
        raise RoutineError("routine request contains something secret")
    return text


def _string_values(value) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            out.extend(_string_values(v))
    elif isinstance(value, (list, tuple)):
        for v in value:
            out.extend(_string_values(v))
    return out


def sanitize_steps(actions) -> list[dict]:
    """Validate/sanitize actions into JSON routine steps or raise."""
    guard = SafetyGuard()
    raw_steps = []
    for a in actions or []:
        if isinstance(a, dict):
            kind = str(a.get("kind") or "")
            args = a.get("args") if isinstance(a.get("args"), dict) else {
                k: v for k, v in a.items() if k != "kind"}
        else:
            kind = str(getattr(a, "kind", "") or "")
            args = getattr(a, "args", None) or {}
        raw_steps.append((kind, copy.deepcopy(args)))
    if not raw_steps:
        raise RoutineError("routine needs at least one step")
    if len(raw_steps) > MAX_STEPS:
        raise RoutineError(f"routine has more than {MAX_STEPS} steps")
    out: list[dict] = []
    for idx, (kind, args) in enumerate(raw_steps, 1):
        if kind not in _SAFE_KINDS:
            raise RoutineError(
                f"step {idx}: action {kind!r} cannot be saved in a routine "
                "(bare coordinates/risky actions are never replayed)")
        if kind == "scroll" and ("x" in args or "y" in args):
            raise RoutineError(f"step {idx}: positioned scroll cannot be saved")
        try:
            action = Action(kind, copy.deepcopy(args),
                            source="routine-validate")
        except Exception as exc:
            raise RoutineError(f"step {idx}: invalid action ({exc})") from None
        for value in _string_values(action.args):
            if redact(value) != value:
                raise RoutineError(f"step {idx}: contains something secret")
        verdict = guard.check(action)
        if verdict.verdict != "ok":
            raise RoutineError(
                f"step {idx}: refused by safety ({verdict.verdict}: {verdict.reason})")
        out.append({"kind": kind, "args": copy.deepcopy(action.args)})
    return out


class Routines:
    """Owner-only routine store (atomic JSON with lock, bounded, corrupt-safe)."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path.with_name(self.path.name + ".lock"),
                     os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RoutineError(f"cannot read {self.path}: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != VERSION:
            raise RoutineError(f"cannot read {self.path}: unsupported version")
        items = raw.get("routines")
        if not isinstance(items, dict):
            raise RoutineError(f"cannot read {self.path}: no routines table")
        out: dict[str, dict] = {}
        for name, entry in items.items():
            if not isinstance(entry, dict):
                continue
            try:
                clean_name = _check_name(str(entry.get("name") or name))
                steps = sanitize_steps(entry.get("steps"))
                request = _check_request(entry.get("request", ""))
            except RoutineError:
                continue
            out[clean_name.lower()] = {
                "name": clean_name,
                "request": request,
                "steps": steps,
                "created": entry.get("created", 0),
                "updated": entry.get("updated", 0),
                "uses": int(entry.get("uses", 0) or 0),
            }
        return out

    def _write(self, routines: dict[str, dict]) -> None:
        if not routines:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            return
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": VERSION, "routines": routines}, fh,
                          ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def list(self) -> list[dict]:
        try:
            items = self._read()
        except RoutineError:
            return []
        return sorted(items.values(), key=lambda r: r["name"].lower())

    def get(self, name: str) -> dict | None:
        try:
            key = _check_name(name).lower()
        except RoutineError:
            return None
        try:
            items = self._read()
        except RoutineError:
            return None
        return items.get(key)

    def replay_actions(self, name: str) -> list[Action]:
        entry = self.get(name)
        if not entry:
            raise RoutineError(f"routine {name!r} not found")
        out = []
        for step in entry["steps"]:
            out.append(Action(step["kind"], copy.deepcopy(step["args"]),
                              source=f"routine:{entry['name']}"))
        return out

    def save(self, name: str, actions, *, request: str = "",
             verified: bool = False) -> dict:
        if verified is not True:
            raise RoutineError("only independently verified tasks can be saved as routines")
        clean_name = _check_name(name)
        steps = sanitize_steps(actions)
        clean_request = _check_request(request)
        now = time.time()
        with self._locked():
            items = self._read()
            key = clean_name.lower()
            existing = items.get(key)
            if existing is None and len(items) >= MAX_ROUTINES:
                raise RoutineError(
                    f"at most {MAX_ROUTINES} routines are stored; delete one first")
            items[key] = {
                "name": existing["name"] if existing else clean_name,
                "request": clean_request,
                "steps": steps,
                "created": existing["created"] if existing else now,
                "updated": now,
                "uses": existing["uses"] if existing else 0,
            }
            self._write(items)
            return items[key]

    def record_use(self, name: str) -> None:
        try:
            key = _check_name(name).lower()
        except RoutineError:
            return
        try:
            with self._locked():
                items = self._read()
                entry = items.get(key)
                if entry is None:
                    return
                entry["uses"] = int(entry.get("uses", 0)) + 1
                entry["updated"] = time.time()
                self._write(items)
        except Exception:
            pass

    def delete(self, name: str) -> bool:
        try:
            key = _check_name(name).lower()
        except RoutineError:
            return False
        with self._locked():
            try:
                items = self._read()
            except RoutineError:
                return False
            if key not in items:
                return False
            del items[key]
            self._write(items)
            return True


class RoutineReplayProvider:
    """Return saved routine actions one-by-one before delegating replans."""

    def __init__(self, inner, name: str, actions):
        self.inner = inner
        self.routine_name = str(name)
        self._actions = list(actions)
        self._pending = list(actions)
        self._done = False
        self.last_routine_id: str | None = None

    def __getattr__(self, attr):
        return getattr(self.inner, attr)

    @property
    def name(self):
        return getattr(self.inner, "name", type(self.inner).__name__)

    def clear_caches(self) -> None:
        self._pending = list(self._actions)
        self._done = False
        self.last_routine_id = None
        fn = getattr(self.inner, "clear_caches", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def close(self) -> None:
        fn = getattr(self.inner, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _step(self):
        if self._done:
            return None
        if self._pending:
            self.last_routine_id = self.routine_name
            return [self._pending.pop(0)]
        self._done = True
        return []

    def plan(self, instruction, frame, history):
        step = self._step()
        if step is not None:
            return step
        return self.inner.plan(instruction, frame, history)

    def plan_stream(self, instruction, frames, history):
        step = self._step()
        if step is not None:
            return step
        fn = getattr(self.inner, "plan_stream", None)
        if callable(fn):
            return fn(instruction, frames, history)
        frame = frames[-1] if frames else None
        return self.inner.plan(instruction, frame, history)
