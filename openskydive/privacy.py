"""Private-mode target binding, capture planning and frame guarding.

Private mode is fail-closed: the session binds one app instance (its PID plus
its Linux ``/proc`` start time so a reused PID cannot impersonate it), captures
only that instance's own windows onto a black canvas, and refuses to fall back
to a full-screen capture when the target has no visible window.  A frame whose
owner is not the bound target, or a frame arriving after the target exited or
its PID was reused, permanently trips the :class:`FrameGuard` for that session.

Everything in this module is pure and testable without a display; the X11 and
portal backends in :mod:`openskydive.frames` / :mod:`openskydive.portal` use
these helpers for the actual capture.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import logging_utils as _logging
from .redact import redact_window_context


# User-facing errors / constants (kept as constants so callers and tests do not
# accidentally drift from the privacy contract).
NO_TARGET_WINDOW = "no target window"
NO_TARGET_PIXELS = "no target pixels"
FRAME_NOT_BOUND = "frame not from the bound target"
TARGET_EXITED = "target exited or its pid was reused"
EMPTY_PRIVATE_QUERY = "--private needs an app name"
BAD_PID_QUERY = "pid:N needs a number"
PRIVATE_NEEDS_TARGET = "Private mode without a bound target"
WINDOW_OUTSIDE_PLAN = "window outside the plan"
NO_COMPOSITE_OR_DAMAGE = "no Composite or Damage"
NO_COMPOSITE_DAMAGE_MESSAGE = (
    "Private mode needs the X Composite and Damage extensions for X11 capture"
)
DEFAULT_PADDING = 8
CROP_PADDING = DEFAULT_PADDING


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    """Log a privacy decision/event without touching pixels or frames."""
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("privacy", event, data or {}, level=level)
    except Exception:
        pass


def _safe_label(value: Any) -> Any:
    """Mask sensitive window-like titles and redact credentials in labels."""
    if isinstance(value, str):
        try:
            return redact_window_context(value)
        except Exception:
            return _logging.redact(value)
    return value


def _query_fields(query: Any) -> dict:
    if isinstance(query, str):
        return {"query_chars": len(query), "query": _safe_label(query)}
    return {"query_type": type(query).__name__}


def _binding_fields(binding: "TargetBinding | None") -> dict:
    if binding is None:
        return {}
    return {
        "pid": binding.pid,
        "start_time": binding.start_time,
        "name": _safe_label(binding.name),
        "window_id": binding.window_id,
        "display": binding.display,
    }


class PrivacyError(ValueError):
    """Invalid target selection or privacy configuration."""


class NoTargetWindow(RuntimeError):
    """Private mode has no visible target window to capture."""

    def __init__(self, message: str = NO_TARGET_WINDOW) -> None:
        super().__init__(message)


class _RectEq:
    """Mixin giving tuple-like geometry comparison against lists as well."""

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (list, tuple)):
            try:
                return tuple(self) == tuple(other)  # type: ignore[arg-type]
            except TypeError:
                return False
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return NotImplemented
        return not result


class _RectTuple(_RectEq, tuple):
    __hash__ = tuple.__hash__


def _seq(value: Sequence[Any]) -> _RectTuple:
    return _RectTuple(value)


# ---------------------------------------------------------------------------
# Linux process identity (/proc)
# ---------------------------------------------------------------------------


def start_time_from_stat(stat_text: str) -> int | None:
    """Return field 22 (``starttime``) from Linux ``/proc/<pid>/stat`` text.

    Field 2 (the command name) is enclosed in parentheses and may itself
    contain spaces or ``)`` characters, so parse from after the *last* ``)``.
    The remaining text starts at field 3 (state); ``starttime`` is therefore
    index 19 of the whitespace-separated remainder.  Returns ``None`` for
    malformed input.
    """
    if not isinstance(stat_text, str):
        return None
    close = stat_text.rfind(")")
    if close < 0:
        return None
    fields = stat_text[close + 1:].split()
    if len(fields) <= 19:
        return None
    try:
        value = int(fields[19])
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def exe_name(value: Any, proc_root: str | os.PathLike[str] = "/proc") -> str | None:
    """Executable basename, dropping the ``" (deleted)"`` suffix /proc adds.

    Accepts either an executable path (``"/usr/bin/app (deleted)"``) or a PID
    (``42``), in which case ``<proc_root>/42/exe`` is read.  Returns ``None``
    when no usable name exists.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        link = ProcessProbe(proc_root).exe_path(value)
        if not link:
            return None
        value = link
    elif isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        return None
    path = value[:-len(" (deleted)")] if value.endswith(" (deleted)") else value
    name = path.rsplit("/", 1)[-1]
    return name or None


class ProcessProbe:
    """Linux process identity probe, injectable over a fake ``/proc`` tree."""

    def __init__(self, proc_root: str | os.PathLike[str] = "/proc",
                 root: str | os.PathLike[str] | None = None) -> None:
        if root is not None:
            proc_root = root
        self.proc_root = os.fspath(proc_root)
        self.root = self.proc_root

    def _pid_path(self, pid: int | str, *parts: str) -> str:
        return os.path.join(self.proc_root, str(int(pid)), *parts)

    def stat_text(self, pid: int | str) -> str | None:
        try:
            with open(self._pid_path(pid, "stat"), "r", encoding="utf-8",
                      errors="replace") as fh:
                return fh.read()
        except (OSError, ValueError):
            return None

    def start_time(self, pid: int | str) -> int | None:
        text = self.stat_text(pid)
        return start_time_from_stat(text) if text is not None else None

    def comm(self, pid: int | str) -> str | None:
        try:
            with open(self._pid_path(pid, "comm"), "r", encoding="utf-8",
                      errors="replace") as fh:
                value = fh.read().strip()
            return value or None
        except (OSError, ValueError):
            return None

    def exe_path(self, pid: int | str) -> str | None:
        try:
            return os.readlink(self._pid_path(pid, "exe"))
        except (OSError, ValueError):
            return None

    def exe_name(self, pid: int | str) -> str | None:
        link = self.exe_path(pid)
        return exe_name(link) if link else None

    def names(self, pid: int | str) -> list[str]:
        out: list[str] = []
        comm = self.comm(pid)
        if comm:
            out.append(comm)
        exe = self.exe_name(pid)
        if exe and exe not in out:
            out.append(exe)
        return out

    def pid_alive(self, pid: int | str) -> bool:
        return self.start_time(pid) is not None


def names(pid: int | str, proc_root: str | os.PathLike[str] = "/proc",
          probe: ProcessProbe | None = None) -> list[str]:
    """Names a process answers to: ``/proc/PID/comm`` and exe basename."""
    return (probe or ProcessProbe(proc_root)).names(pid)


# ---------------------------------------------------------------------------
# Target binding / resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetBinding:
    """One app instance, pinned by PID and process start time."""

    pid: int
    start_time: int
    name: str = ""
    query: str = ""
    window_id: int | None = None
    display: str | int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "start_time": self.start_time,
            "name": self.name,
            "query": self.query,
            "window_id": self.window_id,
            "display": self.display,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "TargetBinding":
        return cls(
            pid=int(data.get("pid", 0) or 0),
            start_time=int(data.get("start_time", data.get("starttime", 0)) or 0),
            name=str(data.get("name", "") or ""),
            query=str(data.get("query", "") or ""),
            window_id=(None if data.get("window_id") is None
                       else int(data["window_id"])),
            display=data.get("display"),
        )


def binding_from_any(value: Any) -> TargetBinding | None:
    """Best-effort conversion of a scope/owner mapping/object to a binding."""
    if value is None or value is False:
        return None
    if isinstance(value, TargetBinding):
        return value
    # CaptureScope (defined below) or a similar wrapper.
    for attr in ("binding", "target"):
        if hasattr(value, attr) and not isinstance(value, Mapping):
            inner = getattr(value, attr)
            if inner is not None and inner is not value:
                converted = binding_from_any(inner)
                if converted is not None:
                    return converted
    if isinstance(value, Mapping):
        for key in ("binding", "target", "owner"):
            nested = value.get(key)
            if nested is not None and nested is not value:
                converted = binding_from_any(nested)
                if converted is not None:
                    return converted
        if "pid" in value or "start_time" in value or "starttime" in value:
            return TargetBinding.from_mapping(value)
        return None
    if hasattr(value, "pid"):
        pid = getattr(value, "pid", None)
        start = getattr(value, "start_time", getattr(value, "starttime", None))
        if pid is None or start is None:
            return None
        return TargetBinding(
            pid=int(pid),
            start_time=int(start),
            name=str(getattr(value, "name", "") or ""),
            query=str(getattr(value, "query", "") or ""),
            window_id=getattr(value, "window_id", None),
            display=getattr(value, "display", None),
        )
    return None


class TargetCandidate:
    """A candidate process (and optionally its window) for ``--private``.

    Fields mirror Freefall's ``Candidate`` with a small Python convenience:
    ``names`` can be passed directly, or derived from ``name``/``exe`` and an
    optional ``owner`` binding.  A candidate created from a single window may
    carry ``window_id``/``owner``.
    """

    def __init__(
        self,
        pid: int | None = None,
        name: str = "",
        exe: str = "",
        start_time: int | None = None,
        window_id: int | None = None,
        owner: Any = None,
        names: Iterable[str] | None = None,
        binding: TargetBinding | None = None,
        *,
        query: str = "",
        display: Any = None,
        **extra: Any,
    ) -> None:
        owner_binding = binding_from_any(binding) if binding is not None else None
        if owner_binding is None and owner is not None:
            owner_binding = binding_from_any(owner)
        pid_value = pid if pid is not None else extra.get("pid")
        if pid_value is None and owner_binding is not None:
            pid_value = owner_binding.pid
        start_value = start_time if start_time is not None else extra.get("start_time")
        if start_value is None and owner_binding is not None:
            start_value = owner_binding.start_time
        if pid_value is None:
            pid_value = 0
        if start_value is None:
            start_value = 0
        self.pid = int(pid_value)
        self.start_time = int(start_value)
        self.name = str(name or (owner_binding.name if owner_binding else "") or "")
        self.exe = str(exe or "")
        self.window_id = (window_id if window_id is not None else
                          (owner_binding.window_id if owner_binding else None))
        self.owner = owner if owner is not None else owner_binding
        self.query = query or (owner_binding.query if owner_binding else "")
        self.display = (display if display is not None else
                        (owner_binding.display if owner_binding else None))

        collected: list[str] = []
        if names is not None:
            for item in names:
                text = str(item).strip()
                if text and text not in collected:
                    collected.append(text)
        if self.name:
            text = str(self.name).strip()
            if text and text not in collected:
                collected.append(text)
        if owner_binding and owner_binding.name:
            text = str(owner_binding.name).strip()
            if text and text not in collected:
                collected.append(text)
        if self.exe:
            base = exe_name(self.exe)
            if base and base not in collected:
                collected.append(base)
        # Optional AT-SPI app name / WM_CLASS passed via extra keyword.
        for key in ("app_name", "wm_class", "title"):
            val = extra.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in collected:
                collected.append(val.strip())
        self._names = collected

    @property
    def names(self) -> list[str]:
        return list(self._names)

    @property
    def binding(self) -> TargetBinding:
        return TargetBinding(
            pid=self.pid,
            start_time=self.start_time,
            name=self.name or (self._names[0] if self._names else ""),
            query=self.query,
            window_id=self.window_id,
            display=self.display,
        )

    def __repr__(self) -> str:
        return (f"TargetCandidate(pid={self.pid!r}, name={self.name!r}, "
                f"exe={self.exe!r}, start_time={self.start_time!r}, "
                f"window_id={self.window_id!r})")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, TargetCandidate):
            return NotImplemented
        return (self.pid, self.start_time, self.name, self.exe,
                self.window_id, self._names) == (
                    other.pid, other.start_time, other.name, other.exe,
                    other.window_id, other._names)


def _candidate_names(candidate: Any) -> list[str]:
    if isinstance(candidate, TargetCandidate):
        out = list(candidate._names)
    elif isinstance(candidate, Mapping):
        out = []
        if candidate.get("name"):
            out.append(str(candidate["name"]))
        if candidate.get("exe"):
            base = exe_name(str(candidate["exe"]))
            if base:
                out.append(base)
        raw_names = candidate.get("names") or ()
        if isinstance(raw_names, str):
            raw_names = [raw_names]
        out.extend(str(n) for n in raw_names)
        for key in ("app_name", "wm_class", "title"):
            if candidate.get(key):
                out.append(str(candidate[key]))
    else:
        out = []
        for attr in ("names", "name", "app_name", "wm_class", "title"):
            value = getattr(candidate, attr, None)
            if isinstance(value, str):
                out.append(value)
            elif value:
                try:
                    out.extend(str(v) for v in value)
                except TypeError:
                    pass
        exe = getattr(candidate, "exe", None)
        if exe:
            base = exe_name(str(exe))
            if base:
                out.append(base)
    cleaned: list[str] = []
    for item in out:
        text = str(item).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _candidate_binding(candidate: Any) -> TargetBinding | None:
    if isinstance(candidate, TargetCandidate):
        return candidate.binding
    if isinstance(candidate, TargetBinding):
        return candidate
    if isinstance(candidate, Mapping):
        if "binding" in candidate:
            converted = binding_from_any(candidate.get("binding"))
            if converted is not None:
                return converted
        if "pid" in candidate or "start_time" in candidate:
            data = dict(candidate)
            if "name" not in data:
                names_list = _candidate_names(candidate)
                if names_list:
                    data["name"] = names_list[0]
            return TargetBinding.from_mapping(data)
        return None
    return binding_from_any(candidate)


def _merge_bindings(bindings: list[TargetBinding], query: str) -> list[TargetBinding]:
    """Merge duplicates of the same process instance (pid + start time)."""
    merged: dict[tuple[int, int], TargetBinding] = {}
    window_ids: dict[tuple[int, int], set[int | None]] = {}
    for binding in bindings:
        key = (int(binding.pid), int(binding.start_time))
        if key not in merged:
            merged[key] = binding
            window_ids[key] = {binding.window_id}
        else:
            window_ids[key].add(binding.window_id)
            if not merged[key].name and binding.name:
                merged[key] = TargetBinding(
                    pid=binding.pid, start_time=binding.start_time,
                    name=binding.name, query=merged[key].query or query,
                    window_id=merged[key].window_id,
                    display=merged[key].display or binding.display)
    out: list[TargetBinding] = []
    for key in sorted(merged):
        binding = merged[key]
        wids = window_ids[key]
        window_id = next(iter(wids)) if len(wids) == 1 else None
        out.append(TargetBinding(
            pid=binding.pid,
            start_time=binding.start_time,
            name=binding.name,
            query=binding.query or query,
            window_id=window_id,
            display=binding.display,
        ))
    return out


def resolve_target(query: str, candidates: Iterable[Any]) -> TargetBinding:
    """Resolve ``--private`` query (exact case-insensitive app name or ``pid:N``).

    More than one running instance of a name (or more than one matching PID
    entry) is refused so the user can disambiguate with ``pid:N``.
    """
    q = (query or "").strip() if isinstance(query, str) else ""
    cand_list = list(candidates or ())
    if not q:
        _log("resolve_refused", {
            "reason": "empty_query",
            "candidate_count": len(cand_list),
            **_query_fields(query),
        }, level="WARNING")
        raise PrivacyError(EMPTY_PRIVATE_QUERY)

    if q[:4].lower() == "pid:":
        raw_pid = q[4:].strip()
        try:
            if not raw_pid or raw_pid.startswith(("+", "-")):
                raise ValueError
            pid = int(raw_pid, 10)
        except (TypeError, ValueError):
            _log("resolve_refused", {
                "reason": "bad_pid_query",
                "mode": "pid",
                "candidate_count": len(cand_list),
                **_query_fields(query),
            }, level="WARNING")
            raise PrivacyError(BAD_PID_QUERY) from None
        hits: list[TargetBinding] = []
        for cand in cand_list:
            binding = _candidate_binding(cand)
            if binding is None:
                # A bare pid mapping/value still means that PID.
                try:
                    if int(getattr(cand, "pid")) == pid:
                        binding = binding_from_any(cand)
                except Exception:
                    binding = None
            if binding is not None and int(binding.pid) == pid:
                hits.append(binding)
        merged = _merge_bindings(hits, q)
        if not merged:
            _log("resolve_refused", {
                "reason": "no_match",
                "mode": "pid",
                "pid": pid,
                "candidate_count": len(cand_list),
                **_query_fields(query),
            }, level="WARNING")
            raise PrivacyError(
                f"--private {q}: no app with a window or accessibility tree has that pid")
        if len(merged) > 1:
            pids = ", ".join(str(b.pid) for b in merged)
            _log("resolve_refused", {
                "reason": "ambiguous",
                "mode": "pid",
                "pid": pid,
                "instance_count": len(merged),
                "pids": [b.pid for b in merged],
                "start_times": [b.start_time for b in merged],
                "candidate_count": len(cand_list),
                **_query_fields(query),
            }, level="WARNING")
            raise PrivacyError(
                f"--private {q}: {len(merged)} running instances; "
                f"pick one with --private pid:N ({pids})")
        binding = merged[0]
        _log("resolved", {
            "mode": "pid",
            "candidate_count": len(cand_list),
            "instance_count": 1,
            **_query_fields(query),
            **_binding_fields(binding),
        }, level="INFO")
        return binding

    lowered = q.lower()
    exact: list[TargetBinding] = []
    prefix: list[TargetBinding] = []
    for cand in cand_list:
        names_list = _candidate_names(cand)
        binding = _candidate_binding(cand)
        if binding is None:
            # Allow fake candidate objects with pid/start_time/names only.
            pid = getattr(cand, "pid", None)
            start = getattr(cand, "start_time", None)
            if pid is None or start is None:
                continue
            binding = TargetBinding(pid=int(pid), start_time=int(start),
                                    name=names_list[0] if names_list else "")
        normalized = [n.strip().lower() for n in names_list if n.strip()]
        if lowered in normalized:
            exact.append(binding)
        elif any(n.startswith(lowered) for n in normalized):
            prefix.append(binding)
    match_kind = "exact" if exact else "prefix"
    chosen = exact if exact else prefix
    merged = _merge_bindings(chosen, q)
    if not merged:
        _log("resolve_refused", {
            "reason": "no_match",
            "mode": "name",
            "candidate_count": len(cand_list),
            "exact_matches": len(exact),
            "prefix_matches": len(prefix),
            **_query_fields(query),
        }, level="WARNING")
        raise PrivacyError(
            f"--private {q}: no app with a window or accessibility tree has that name")
    if len(merged) > 1:
        pids = ", ".join(str(b.pid) for b in merged)
        _log("resolve_refused", {
            "reason": "ambiguous",
            "mode": "name",
            "match_kind": match_kind,
            "instance_count": len(merged),
            "pids": [b.pid for b in merged],
            "start_times": [b.start_time for b in merged],
            "candidate_count": len(cand_list),
            "exact_matches": len(exact),
            "prefix_matches": len(prefix),
            **_query_fields(query),
        }, level="WARNING")
        raise PrivacyError(
            f"--private {q}: {len(merged)} running instances; "
            f"pick one with --private pid:N ({pids})")
    binding = merged[0]
    _log("resolved", {
        "mode": "name",
        "match_kind": match_kind,
        "candidate_count": len(cand_list),
        "instance_count": 1,
        "exact_matches": len(exact),
        "prefix_matches": len(prefix),
        **_query_fields(query),
        **_binding_fields(binding),
    }, level="INFO")
    return binding


def merge_candidates(candidates: Iterable[Any]) -> list[Any]:
    """Merge candidate objects that describe the same process instance."""
    out: list[Any] = []
    by_key: dict[tuple[int, int], TargetCandidate] = {}
    for cand in candidates:
        if not isinstance(cand, TargetCandidate):
            out.append(cand)
            continue
        key = (cand.pid, cand.start_time)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = TargetCandidate(
                pid=cand.pid,
                name=cand.name,
                exe=cand.exe,
                start_time=cand.start_time,
                window_id=cand.window_id,
                owner=cand.owner,
                names=cand.names,
                query=cand.query,
                display=cand.display,
            )
            out.append(by_key[key])
        else:
            existing._names = _ordered_union(existing._names, cand._names)
            if not existing.name and cand.name:
                existing.name = cand.name
            if not existing.exe and cand.exe:
                existing.exe = cand.exe
            if existing.window_id != cand.window_id:
                existing.window_id = None
    return out


def _ordered_union(a: Iterable[str], b: Iterable[str]) -> list[str]:
    out: list[str] = []
    for item in (*a, *b):
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# Capture scope and capture planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True, init=False)
class CaptureScope:
    """What a capture may show: full screen or one bound target app instance."""

    binding: TargetBinding | None = None
    name: str = ""
    display: str | int | None = None
    window_id: int | None = None
    mode: str = "full"

    def __init__(
        self,
        binding: Any = None,
        name: str = "",
        display: Any = None,
        window_id: int | None = None,
        *,
        target: Any = None,
        mode: str | None = None,
        full_screen: bool = False,
        private: bool | None = None,
    ) -> None:
        raw = binding if binding is not None else target
        if isinstance(raw, CaptureScope):
            normalized = raw.binding
            if not name:
                name = raw.name
            if display is None:
                display = raw.display
            if window_id is None:
                window_id = raw.window_id
        else:
            normalized = binding_from_any(raw) if raw is not None else None
        if full_screen or private is False or mode in ("full", "fullscreen",
                                                       "full-screen", "monitor"):
            normalized = None
        computed_mode = "private" if normalized is not None else "full"
        if mode is None:
            mode = computed_mode
        object.__setattr__(self, "binding", normalized)
        object.__setattr__(self, "name", name or (
            normalized.name if normalized is not None else ""))
        object.__setattr__(self, "display", display if display is not None else (
            normalized.display if normalized is not None else None))
        object.__setattr__(self, "window_id", window_id if window_id is not None
                           else (normalized.window_id if normalized is not None
                                 else None))
        object.__setattr__(self, "mode", mode)

    @property
    def target(self) -> TargetBinding | None:
        return self.binding

    @property
    def is_private(self) -> bool:
        return self.binding is not None

    @property
    def private(self) -> bool:
        return self.binding is not None

    @property
    def full_screen(self) -> bool:
        return self.binding is None

    @classmethod
    def private_scope(cls, binding: Any, *, name: str = "",
                      display: Any = None, window_id: int | None = None
                      ) -> "CaptureScope":
        return cls(binding=binding, name=name, display=display,
                   window_id=window_id, mode="private")

    @classmethod
    def full(cls, display: Any = None) -> "CaptureScope":
        return cls(display=display, mode="full")


class CapturePlan(_RectEq):
    """Plan for one frame: crop region in canvas coords and target keep masks."""

    def __init__(self, region: Sequence[Any], keep: Sequence[Any] | None,
                 windows: int | None, canvas_size: Sequence[int]) -> None:
        self.region = _seq(region)
        self.keep = (None if keep is None else
                     _seq(_seq(r) for r in keep))
        self.windows = windows
        self.canvas_size = (int(canvas_size[0]), int(canvas_size[1]))

    @property
    def bbox(self) -> Sequence[Any]:
        return self.region

    @property
    def rect(self) -> Sequence[Any]:
        return self.region

    @property
    def crop_rect(self) -> Sequence[Any]:
        return self.region

    @property
    def keep_rects(self) -> Sequence[Any] | None:
        return self.keep

    @property
    def x(self) -> Any:
        return self.region[0]

    @property
    def y(self) -> Any:
        return self.region[1]

    @property
    def width(self) -> Any:
        return self.region[2]

    @property
    def height(self) -> Any:
        return self.region[3]

    def __iter__(self):
        yield self.region
        yield self.keep
        yield self.windows

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return (self.region, self.keep, self.windows)[key]
        if isinstance(key, str):
            aliases = {
                "region": self.region, "bbox": self.region, "rect": self.region,
                "keep": self.keep, "windows": self.windows,
                "canvas_size": self.canvas_size,
            }
            return aliases[key]
        raise KeyError(key)

    def __repr__(self) -> str:
        return (f"CapturePlan(region={tuple(self.region)!r}, "
                f"keep={None if self.keep is None else [tuple(r) for r in self.keep]!r}, "
                f"windows={self.windows!r}, canvas_size={self.canvas_size!r})")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CapturePlan):
            return (tuple(self.region) == tuple(other.region)
                    and (self.keep is other.keep or (
                        self.keep is not None and other.keep is not None
                        and tuple(tuple(r) for r in self.keep)
                        == tuple(tuple(r) for r in other.keep)))
                    and self.windows == other.windows
                    and self.canvas_size == other.canvas_size)
        return super().__eq__(other)


def _normalize_canvas_size(canvas_size: Any) -> tuple[int, int]:
    if isinstance(canvas_size, Mapping):
        width = canvas_size.get("width", canvas_size.get("w"))
        height = canvas_size.get("height", canvas_size.get("h"))
        return int(width), int(height)
    if hasattr(canvas_size, "width") and hasattr(canvas_size, "height"):
        return int(canvas_size.width), int(canvas_size.height)
    values = list(canvas_size)
    if len(values) == 2:
        return int(values[0]), int(values[1])
    raise ValueError("canvas_size must be (width, height)")


def _normalize_rect(value: Any) -> tuple[Any, Any, Any, Any] | None:
    if isinstance(value, Mapping):
        if "rect" in value and value.get("rect") is not None:
            return _normalize_rect(value.get("rect"))
        if "x" in value and "y" in value:
            x, y = value.get("x"), value.get("y")
            w = value.get("width", value.get("w"))
            h = value.get("height", value.get("h"))
            if None in (x, y, w, h):
                return None
            try:
                return x, y, w, h
            except Exception:
                return None
        if all(key in value for key in ("x1", "y1", "x2", "y2")):
            x1, y1, x2, y2 = (value["x1"], value["y1"],
                              value["x2"], value["y2"])
            return x1, y1, x2 - x1, y2 - y1
        return None
    if hasattr(value, "rect") and not isinstance(value, (list, tuple)):
        return _normalize_rect(getattr(value, "rect"))
    if hasattr(value, "x1") and hasattr(value, "y1") and hasattr(value, "x2") and hasattr(value, "y2"):
        return (value.x1, value.y1, value.x2 - value.x1,
                value.y2 - value.y1)
    try:
        values = list(value)
    except TypeError:
        return None
    if len(values) == 4:
        return values[0], values[1], values[2], values[3]
    return None


def _rect_values(rect: Any) -> tuple[Any, Any, Any, Any] | None:
    normalized = _normalize_rect(rect)
    if normalized is None:
        return None
    try:
        x, y, w, h = normalized
        if float(w) <= 0 or float(h) <= 0:
            return None
        return x, y, w, h
    except (TypeError, ValueError):
        return None


def _window_visible(item: Any, binding: TargetBinding | None) -> bool:
    if isinstance(item, Mapping):
        if item.get("on_screen") is False or item.get("visible") is False:
            return False
        if item.get("viewable") is False or item.get("hidden") is True:
            return False
        if item.get("minimized") is True:
            return False
        owner_raw = item.get("owner", item.get("binding"))
        if binding is not None:
            if owner_raw is not None:
                owner = binding_from_any(owner_raw)
                if owner is None or not _binding_same_process(binding, owner):
                    return False
            elif "pid" in item and item.get("pid") is not None:
                try:
                    if int(item.get("pid")) != int(binding.pid):
                        return False
                except (TypeError, ValueError):
                    return False
                if item.get("start_time") is not None:
                    try:
                        if int(item.get("start_time")) != int(binding.start_time):
                            return False
                    except (TypeError, ValueError):
                        return False
            elif "window_id" in item and binding.window_id is not None:
                try:
                    if item.get("window_id") is not None and int(item["window_id"]) != int(binding.window_id):
                        return False
                except (TypeError, ValueError):
                    return False
    else:
        if not isinstance(item, (list, tuple)):
            if getattr(item, "on_screen", None) is False:
                return False
            if getattr(item, "visible", None) is False:
                return False
            if getattr(item, "viewable", None) is False:
                return False
            if getattr(item, "hidden", None) is True:
                return False
            if getattr(item, "minimized", None) is True:
                return False
            if binding is not None:
                owner_raw = getattr(item, "owner", None)
                if owner_raw is None:
                    owner_raw = getattr(item, "binding", None)
                if owner_raw is not None:
                    owner = binding_from_any(owner_raw)
                    if owner is None or not _binding_same_process(binding, owner):
                        return False
                elif hasattr(item, "pid"):
                    try:
                        if int(getattr(item, "pid")) != int(binding.pid):
                            return False
                    except (TypeError, ValueError):
                        return False
                    start = getattr(item, "start_time", None)
                    if start is not None and int(start) != int(binding.start_time):
                        return False
    return True


def _item_rect(item: Any) -> tuple[Any, Any, Any, Any] | None:
    if isinstance(item, (list, tuple)) and len(item) == 4:
        return _rect_values(item)
    if isinstance(item, Mapping):
        rect = item.get("rect")
        if rect is None:
            return _rect_values(item)
        return _rect_values(rect)
    if hasattr(item, "rect"):
        return _rect_values(item.rect)
    if all(hasattr(item, attr) for attr in ("x", "y", "width", "height")):
        return _rect_values((item.x, item.y, item.width, item.height))
    if all(hasattr(item, attr) for attr in ("x", "y", "w", "h")):
        return _rect_values((item.x, item.y, item.w, item.h))
    return None


def _normalize_windows(windows: Any) -> list[Any]:
    if windows is None:
        return []
    if isinstance(windows, Mapping):
        if "rect" in windows or "x" in windows or "x1" in windows:
            return [windows]
        # A mapping is not itself a window list; treat its values.
        return list(windows.values())
    if isinstance(windows, (str, bytes)):
        return []
    try:
        return list(windows)
    except TypeError:
        return [windows]


def clamp_rect(rect: Sequence[Any], canvas_size: Sequence[int]
               ) -> tuple[Any, Any, Any, Any] | None:
    """Intersect ``rect`` with the canvas at origin, or None when empty."""
    values = _rect_values(rect)
    if values is None:
        return None
    x, y, w, h = values
    width, height = _normalize_canvas_size(canvas_size)
    x1 = max(x, 0)
    y1 = max(y, 0)
    x2 = min(x + w, width)
    y2 = min(y + h, height)
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2 - x1, y2 - y1


def plan_capture(
    canvas_size: Any,
    windows: Any,
    scope: Any,
    padding: int | float = DEFAULT_PADDING,
    min_rect: Any = None,
) -> CapturePlan:
    """Plan a capture restricted to the bound target's own windows.

    ``canvas_size`` is the screen/canvas ``(width, height)`` in canvas pixels.
    ``windows`` may be a list of ``(x, y, w, h)`` rects or window mappings /
    objects (with ``rect``/``x,y,w,h`` plus optional owner/pid/start_time and
    ``on_screen``/``viewable``/``hidden`` flags).  Only the target's visible
    windows are kept, intersected with the canvas, unioned with ``padding``
    pixels on every side and clamped to the canvas.  Everything outside
    ``keep`` stays black.
    """
    width, height = _normalize_canvas_size(canvas_size)
    if width <= 0 or height <= 0:
        _log("plan_failed", {
            "reason": "invalid_canvas",
            "canvas_size": [width, height],
        }, level="WARNING")
        raise NoTargetWindow(NO_TARGET_WINDOW)
    if scope is None:
        normalized_scope = CaptureScope(mode="full")
    elif isinstance(scope, CaptureScope):
        normalized_scope = scope
    elif isinstance(scope, (TargetBinding, Mapping)):
        if isinstance(scope, Mapping) and str(scope.get("mode", "")).lower() in (
                "full", "fullscreen", "full-screen", "monitor") and not (
                scope.get("binding") or scope.get("target") or scope.get("pid")):
            normalized_scope = CaptureScope(mode="full")
        else:
            normalized_scope = CaptureScope(binding=scope)
    else:
        converted = binding_from_any(scope)
        normalized_scope = (CaptureScope(binding=converted)
                            if converted is not None else CaptureScope(mode="full"))

    if normalized_scope.full_screen:
        plan = CapturePlan((0, 0, width, height), None, None, (width, height))
        _log("plan_created", {
            "mode": "full",
            "canvas_size": [width, height],
            "region": list(plan.region),
            "windows": 0,
            "keep_count": 0,
        }, level="INFO")
        return plan

    binding = normalized_scope.binding
    window_items = _normalize_windows(windows)
    kept: list[tuple[Any, Any, Any, Any]] = []
    filtered_hidden = 0
    filtered_rect = 0
    filtered_clip = 0
    for item in window_items:
        if not _window_visible(item, binding):
            filtered_hidden += 1
            continue
        rect = _item_rect(item)
        if rect is None:
            filtered_rect += 1
            continue
        clamped = clamp_rect(rect, (width, height))
        if clamped is None:
            filtered_clip += 1
            continue
        kept.append(clamped)
    if not kept:
        _log("plan_failed", {
            "reason": "no_visible_target_window",
            "mode": "private",
            "canvas_size": [width, height],
            "input_window_count": len(window_items),
            "kept_count": 0,
            "filtered_hidden": filtered_hidden,
            "filtered_rect": filtered_rect,
            "filtered_clip": filtered_clip,
            **_binding_fields(binding),
        }, level="WARNING")
        raise NoTargetWindow(NO_TARGET_WINDOW)

    x1 = min(r[0] for r in kept)
    y1 = min(r[1] for r in kept)
    x2 = max(r[0] + r[2] for r in kept)
    y2 = max(r[1] + r[3] for r in kept)
    p = padding
    padded = (x1 - p, y1 - p, (x2 - x1) + 2 * p, (y2 - y1) + 2 * p)
    region = clamp_rect(padded, (width, height))
    if region is None:
        _log("plan_failed", {
            "reason": "empty_padded_region",
            "mode": "private",
            "canvas_size": [width, height],
            "input_window_count": len(window_items),
            "kept_count": len(kept),
            **_binding_fields(binding),
        }, level="WARNING")
        raise NoTargetWindow(NO_TARGET_WINDOW)

    if min_rect is not None:
        floor = clamp_rect(min_rect, (width, height))
        if floor is not None:
            ux1 = min(region[0], floor[0])
            uy1 = min(region[1], floor[1])
            ux2 = max(region[0] + region[2], floor[0] + floor[2])
            uy2 = max(region[1] + region[3], floor[1] + floor[3])
            region = (ux1, uy1, ux2 - ux1, uy2 - uy1)
        else:
            # Also accept a (min_width, min_height) size floor.
            try:
                min_w, min_h = int(min_rect[0]), int(min_rect[1])
            except Exception:
                min_w = min_h = 0
            if min_w > region[2] or min_h > region[3]:
                new_w = min(max(min_w, region[2]), width)
                new_h = min(max(min_h, region[3]), height)
                rx = min(int(region[0]), max(0, width - new_w))
                ry = min(int(region[1]), max(0, height - new_h))
                region = (rx, ry, new_w, new_h)

    plan = CapturePlan(region, kept, len(kept), (width, height))
    _log("plan_created", {
        "mode": "private",
        "canvas_size": [width, height],
        "region": list(plan.region),
        "region_size": [int(plan.region[2]), int(plan.region[3])],
        "windows": len(kept),
        "keep_count": len(kept),
        "input_window_count": len(window_items),
        "filtered_hidden": filtered_hidden,
        "filtered_rect": filtered_rect,
        "filtered_clip": filtered_clip,
        "padding": padding,
        "min_rect_present": min_rect is not None,
        **_binding_fields(binding),
    }, level="INFO")
    return plan


# ---------------------------------------------------------------------------
# Pure pixel canvas helpers used by the private X11 backend
# ---------------------------------------------------------------------------


def black_canvas(width: int, height: int) -> bytearray:
    """Return a black RGB24 canvas (everything outside target windows)."""
    return bytearray(max(0, int(width)) * max(0, int(height)) * 3)


def paste_rgb(
    canvas: bytearray,
    canvas_size: Sequence[int],
    src: bytes | bytearray,
    src_size: Sequence[int],
    dst: Sequence[int],
    clip: Sequence[int],
) -> int:
    """Paste an RGB source onto a canvas only inside ``clip``.

    Returns the number of RGB pixels written.  Coordinates and clip are in
    canvas pixels; portions outside the clip or canvas are ignored.
    """
    cw, ch = _normalize_canvas_size(canvas_size)
    sw, sh = int(src_size[0]), int(src_size[1])
    dx, dy = int(dst[0]), int(dst[1])
    clip_x, clip_y, clip_w, clip_h = (int(clip[0]), int(clip[1]),
                                      int(clip[2]), int(clip[3]))
    if sw <= 0 or sh <= 0 or clip_w <= 0 or clip_h <= 0:
        return 0
    if len(src) < sw * sh * 3 or len(canvas) < cw * ch * 3:
        return 0
    x1 = max(dx, clip_x, 0)
    y1 = max(dy, clip_y, 0)
    x2 = min(dx + sw, clip_x + clip_w, cw)
    y2 = min(dy + sh, clip_y + clip_h, ch)
    if x2 <= x1 or y2 <= y1:
        return 0
    n = x2 - x1
    for y in range(y1, y2):
        s = (((y - dy) * sw) + (x1 - dx)) * 3
        d = ((y * cw) + x1) * 3
        canvas[d:d + n * 3] = src[s:s + n * 3]
    return n * (y2 - y1)


def region_clip_for_rect(
    rect: Sequence[Any],
    plan: CapturePlan,
) -> tuple[int, int, int, int] | None:
    """Canvas-pixel clip of ``rect`` inside ``plan.keep`` (or None).

    The plan's ``keep`` entries are in canvas coordinates; a window being
    pasted must fit inside one of them (matching the Freefall fail-closed
    "window outside the plan" rule).  Returns the matching clip rect in
    region-local canvas pixels.
    """
    values = _rect_values(rect)
    if values is None:
        return None
    rx, ry, rw, rh = values
    px, py = plan.region[0], plan.region[1]
    clamped = clamp_rect((rx, ry, rw, rh), plan.canvas_size)
    if clamped is None:
        return None
    keep_lookup = clamped
    for keep in (plan.keep or ()):
        same = (float(keep[0]) == float(keep_lookup[0])
                and float(keep[1]) == float(keep_lookup[1])
                and float(keep[2]) == float(keep_lookup[2])
                and float(keep[3]) == float(keep_lookup[3]))
        if same:
            return (int(round(keep[0] - px)), int(round(keep[1] - py)),
                    int(round(keep[2])), int(round(keep[3])))
    return None


# ---------------------------------------------------------------------------
# Frame guard
# ---------------------------------------------------------------------------


class _TripReason(str):
    """String that is also callable (supports ``guard.tripped`` or ``()``)."""

    def __call__(self) -> str:
        return str(self)


def _probe_start_time(probe: Any, pid: int) -> int | None:
    if probe is None:
        return None
    try:
        if hasattr(probe, "start_time"):
            value = probe.start_time(pid)
        else:
            value = probe(pid)
        if value is None:
            return None
        return int(value)
    except Exception:
        return None


def _binding_same_process(a: TargetBinding, b: TargetBinding) -> bool:
    return (int(a.pid) == int(b.pid)
            and int(a.start_time) == int(b.start_time))


class FrameGuard:
    """Latches Private-mode frame failures for the rest of a session.

    Full-screen scopes have no binding and allow every frame.  Private scopes
    reject (and permanently latch) a frame whose owner is not the bound target
    with ``"frame not from the bound target"``, or a frame after the target
    exited or its PID was reused with
    ``"target exited or its pid was reused"``.  Once tripped, ``allow()``
    returns ``False`` forever; create a new guard to reset.
    """

    def __init__(
        self,
        binding: Any = None,
        probe: Any = None,
        scope: Any = None,
        target: Any = None,
        *,
        pid: int | None = None,
        start_time: int | None = None,
    ) -> None:
        raw = binding
        if raw is None and scope is not None:
            raw = scope
        if raw is None and target is not None:
            raw = target
        if raw is None and pid is not None:
            raw = TargetBinding(pid=int(pid),
                                start_time=int(start_time or 0))
        converted = binding_from_any(raw) if raw is not None else None
        # A full-screen CaptureScope has binding None -> allow-all.
        self.binding = converted
        self._probe = probe
        self._tripped: _TripReason | None = None

    @property
    def tripped(self) -> _TripReason | None:
        return self._tripped

    @property
    def reason(self) -> _TripReason | None:
        return self._tripped

    @property
    def failure(self) -> _TripReason | None:
        return self._tripped

    @property
    def is_tripped(self) -> bool:
        return self._tripped is not None

    @property
    def private(self) -> bool:
        return self.binding is not None

    def _latch(
        self,
        reason: str,
        *,
        cause: str = "unknown",
        owner_binding: TargetBinding | None = None,
        owner: Any = None,
        current_start_time: int | None = None,
    ) -> bool:
        first = self._tripped is None
        self._tripped = _TripReason(reason)
        if first:
            data = {
                "reason": reason,
                "cause": cause,
                "current_start_time": current_start_time,
                **_binding_fields(self.binding),
            }
            if owner_binding is not None:
                data.update({
                    "owner_pid": owner_binding.pid,
                    "owner_start_time": owner_binding.start_time,
                    "owner_window_id": owner_binding.window_id,
                    "owner_name": _safe_label(owner_binding.name),
                })
            elif owner is not None:
                data["owner_type"] = type(owner).__name__
            _log("frame_guard_latched", data, level="WARNING")
        return False

    def allow(self, owner: Any = None, probe: Any = None) -> bool:
        """Check one frame owner and the bound process; latch on failure."""
        if self._tripped is not None:
            return False
        if self.binding is None:
            return True

        # Allow passing a Frame object where the owner metadata lives.
        if (owner is not None and not isinstance(owner, (Mapping, TargetBinding))
                and hasattr(owner, "owner") and not hasattr(owner, "pid")):
            owner = getattr(owner, "owner")
        owner_binding = binding_from_any(owner) if owner is not None else None
        if owner_binding is None:
            return self._latch(FRAME_NOT_BOUND, cause="owner_missing",
                               owner=owner)
        if not _binding_same_process(self.binding, owner_binding):
            if int(self.binding.pid) != int(owner_binding.pid):
                cause = "owner_pid_mismatch"
            elif int(self.binding.start_time) != int(owner_binding.start_time):
                cause = "owner_start_time_mismatch"
            else:
                cause = "owner_mismatch"
            return self._latch(FRAME_NOT_BOUND, cause=cause,
                               owner_binding=owner_binding)
        if (self.binding.window_id is not None
                and owner_binding.window_id is not None
                and int(owner_binding.window_id) != int(self.binding.window_id)):
            return self._latch(FRAME_NOT_BOUND, cause="window_id_mismatch",
                               owner_binding=owner_binding)

        probe_obj = probe if probe is not None else self._probe
        if probe_obj is None:
            probe_obj = ProcessProbe()
        current = _probe_start_time(probe_obj, self.binding.pid)
        if current is None:
            return self._latch(TARGET_EXITED, cause="target_exited",
                               owner_binding=owner_binding)
        if current != int(self.binding.start_time):
            return self._latch(TARGET_EXITED, cause="pid_reused",
                               owner_binding=owner_binding,
                               current_start_time=current)
        return True


# ---------------------------------------------------------------------------
# Lightweight pure paint tracker (Damage coverage) mirroring the X11 rule
# ---------------------------------------------------------------------------


class PaintTracker:
    """Track whether a redirected window has been fully repainted.

    Composite seeds a newly redirected (or resized) window pixmap from the
    screen, which can include other windows.  A window is only usable once
    damage reports covering its whole client area since the redirect/remap.
    """

    def __init__(self) -> None:
        self._frames: dict[Any, dict[str, Any]] = {}

    def tracked(self, frame: Any) -> bool:
        return frame in self._frames

    def track(self, frame: Any, client: Sequence[int],
              size: Sequence[int]) -> None:
        self._frames[frame] = {
            "client": tuple(int(v) for v in client),
            "size": (int(size[0]), int(size[1])),
            "covered": None,
            "painted": False,
        }

    def forget(self, frame: Any) -> None:
        self._frames.pop(frame, None)

    @staticmethod
    def _reset(entry: dict[str, Any]) -> None:
        entry["covered"] = None
        entry["painted"] = False

    def update_client(self, frame: Any, client: Sequence[int]) -> None:
        entry = self._frames.get(frame)
        if entry is None:
            return
        client_t = tuple(int(v) for v in client)
        if entry["client"] != client_t:
            entry["client"] = client_t
            self._reset(entry)

    def on_damage(self, frame: Any, area: Sequence[int]) -> None:
        entry = self._frames.get(frame)
        if entry is None:
            return
        ax, ay, aw, ah = (int(area[0]), int(area[1]),
                          int(area[2]), int(area[3]))
        cov = entry["covered"]
        if cov is None:
            cov = (ax, ay, aw, ah)
        else:
            x1 = min(cov[0], ax)
            y1 = min(cov[1], ay)
            x2 = max(cov[0] + cov[2], ax + aw)
            y2 = max(cov[1] + cov[3], ay + ah)
            cov = (x1, y1, x2 - x1, y2 - y1)
        entry["covered"] = cov
        cx, cy, cw, ch = entry["client"]
        if (cov[0] <= cx and cov[1] <= cy
                and cov[0] + cov[2] >= cx + cw
                and cov[1] + cov[3] >= cy + ch):
            entry["painted"] = True

    def on_map_change(self, frame: Any) -> None:
        entry = self._frames.get(frame)
        if entry is not None:
            self._reset(entry)

    def on_configure(self, frame: Any, width: int, height: int) -> None:
        entry = self._frames.get(frame)
        if entry is None:
            return
        size = (int(width), int(height))
        if entry["size"] != size:
            self._reset(entry)
        entry["size"] = size

    def painted(self, frame: Any) -> bool:
        entry = self._frames.get(frame)
        return bool(entry and entry["painted"])

    def keep_painted(self, reads: Iterable[tuple[Any, Any]]) -> list[Any]:
        return [value for frame, value in reads if self.painted(frame)]
