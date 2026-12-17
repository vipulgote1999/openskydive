"""Verified-success learned recipes (exact + parameterized workflows).

Only tasks whose completion was independently verified are learned.  A
lookup happens once per instruction via the provider wrapper and is a pure
in-memory operation (O(1) exact dictionary hit, then a small bounded list of
precompiled workflow regexes) — a miss adds no model calls or disk I/O and
delegates directly to the normal provider.

Replay deliberately learns only coordinate-free action kinds (open_url,
open_app, type, key, wait, activate_window, scroll, overlay_text, annotate,
overlay_style, speak); raw click/move/drag recipes are not replayed because
screen coordinates can go stale.  All replayed actions still pass through
SafetyGuard and the normal verifier, exactly like model-planned actions.

Parameterized workflows replace literals that appear in both the
instruction and typed/URL action values (plus "search for X" queries) with
regex capture groups and substitute the new request's values into the action
template.  Secrets detected by redaction are never stored; the store is
private (0600) under the state directory, atomic, bounded and versioned.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .actions import Action
from .redact import redact

RECIPE_VERSION = 1
MAX_EXACT = 200
MAX_TEMPLATES = 80
MAX_ACTION_COUNT = 40
_SAFE_KINDS = frozenset({
    "open_url", "open_app", "type", "key", "wait", "activate_window",
    "scroll", "overlay_text", "annotate", "overlay_style", "speak",
})
_DISABLED = {"0", "false", "off", "no", "disable", "disabled"}
_ENABLED = {"1", "true", "on", "yes", "enable", "enabled"}
_PLACEHOLDER_RE = re.compile(r"\{p(\d+)\}")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://\S+")
_PATH_RE = re.compile(r"(?<![\w:/])/(?:[\w.\-]+/)*[\w.\-]+")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_SEARCH_RE = re.compile(
    r"\bsearch(?:ing)?\s+for\s+(.+?)(?=\s*(?:,|\.|\band\b|\bconfirm\b|\bverify\b|$))",
    re.I)


def normalize_instruction(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\r", " ").replace("\n", " ")).strip()


def _exact_key(text: str) -> str:
    return normalize_instruction(text).lower()


def _safe_actions(actions: list[dict]) -> bool:
    if not actions or len(actions) > MAX_ACTION_COUNT:
        return False
    for item in actions:
        if not isinstance(item, dict):
            return False
        kind = str(item.get("kind") or "")
        args = item.get("args")
        if kind not in _SAFE_KINDS or not isinstance(args, dict):
            return False
        if kind in ("scroll",) and ("x" in args or "y" in args):
            return False
    return True


def _action_dicts(actions) -> list[dict]:
    out: list[dict] = []
    for a in actions or []:
        if isinstance(a, dict):
            kind = str(a.get("kind") or "")
            args = a.get("args") if isinstance(a.get("args"), dict) else {
                k: v for k, v in a.items() if k != "kind"}
        else:
            kind = str(getattr(a, "kind", "") or "")
            args = getattr(a, "args", None) or {}
        out.append({"kind": kind, "args": copy.deepcopy(args)})
    return out


def _contains_secret(texts: list[str]) -> bool:
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        try:
            if redact(text) != text:
                return True
        except Exception:
            pass
    return False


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


def _param_pattern(value: str) -> str:
    v = str(value or "")
    if _EMAIL_RE.fullmatch(v):
        return r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    if re.match(r"^https?://", v):
        return r"https?://\S+"
    if re.match(r"^/(?:[\w.\-]+/)*[\w.\-]+$", v):
        return r"/(?:[\w.\-]+/)*[\w.\-]+"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", v):
        return r"-?\d+(?:\.\d+)?"
    if re.fullmatch(r"[A-Za-z0-9._%+-]+", v) and "@" not in v:
        return r"[A-Za-z0-9._%+-]+?"
    return r".+?"


def _find_param_values(instruction: str, actions: list[dict]) -> list[str]:
    """Literals to parameterize (longest first), grounded in actions."""
    low = instruction.lower()
    cands: list[str] = []
    action_strings: list[str] = []
    for item in actions:
        kind = item["kind"]
        args = item["args"]
        if kind == "type":
            value = args.get("text")
            if isinstance(value, str) and value:
                action_strings.append(value)
                if value.lower() in low:
                    cands.append(value)
        elif kind == "open_url":
            value = args.get("url")
            if isinstance(value, str) and value:
                action_strings.append(value)
                if value.lower() in low:
                    cands.append(value)
        elif kind in ("key", "wait", "open_app", "activate_window"):
            continue
        else:
            for s in _string_values(args):
                action_strings.append(s)
    # "search for X" / query phrases that appear inside typed URLs or text.
    for m in _SEARCH_RE.finditer(instruction):
        phrase = m.group(1).strip().strip("'\"")
        if len(phrase) >= 2 and any(phrase.lower() in s.lower()
                                    for s in action_strings):
            cands.append(phrase)
    # Common structured literals present in the instruction and in actions.
    for rx in (_EMAIL_RE, _PATH_RE):
        for m in rx.finditer(instruction):
            val = m.group(0)
            if len(val) >= 3 and any(val.lower() in s.lower()
                                     for s in action_strings):
                cands.append(val)
    # Longest first; drop values contained inside a longer chosen value.
    unique: list[str] = []
    for val in sorted(dict.fromkeys(cands), key=len, reverse=True):
        if not val or len(val) < 2:
            continue
        if any(val in longer for longer in unique):
            continue
        if val.lower() not in low:
            continue
        unique.append(val)
    return unique[:6]


def _escaped_literal(text: str) -> str:
    esc = re.escape(text)
    return esc.replace(r"\ ", r"\s+")


def _build_parameterized(instruction: str, actions: list[dict]):
    values = _find_param_values(instruction, actions)
    if not values:
        return None
    # Collect non-overlapping case-insensitive occurrences, longest first.
    occupied: list[tuple[int, int, str]] = []
    param_ids: dict[str, int] = {}
    for value in values:
        pat = re.compile(re.escape(value), re.I)
        for m in pat.finditer(instruction):
            s, e = m.start(), m.end()
            if any(not (e <= os_ or s >= oe_) for os_, oe_, _ in occupied):
                continue
            if value not in param_ids:
                param_ids[value] = len(param_ids)
            occupied.append((s, e, value))
    if not occupied:
        return None
    occupied.sort(key=lambda x: x[0])
    parts: list[str] = []
    prev = 0
    seen_ids: set[str] = set()
    id_for_occurrence: list[tuple[int, int, str]] = []
    for s, e, value in occupied:
        parts.append(re.escape(instruction[prev:s]).replace(r"\ ", r"\s+"))
        pid = f"p{param_ids[value]}"
        id_for_occurrence.append((s, e, pid))
        if pid in seen_ids:
            parts.append(f"(?P={pid})")
        else:
            parts.append(f"(?P<{pid}>{_param_pattern(value)})")
            seen_ids.add(pid)
        prev = e
    parts.append(re.escape(instruction[prev:]).replace(r"\ ", r"\s+"))
    pattern = "^" + "".join(parts) + "$"
    try:
        regex = re.compile(pattern, re.I)
    except re.error:
        return None
    m = regex.match(instruction)
    if not m:
        return None
    params = {name: m.group(name) for name in regex.groupindex}
    template_actions = copy.deepcopy(actions)
    replacements = []
    for value, idx in sorted(param_ids.items(), key=lambda kv: len(kv[0]), reverse=True):
        replacements.append((value, f"{{p{idx}}}"))

    def subst_str(text: str) -> str:
        out = str(text)
        for value, token in replacements:
            out = re.sub(re.escape(value), lambda _m, t=token: t, out, flags=re.I)
        return out

    def subst_obj(obj):
        if isinstance(obj, str):
            return subst_str(obj)
        if isinstance(obj, dict):
            return {k: subst_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [subst_obj(v) for v in obj]
        return obj

    template_actions = subst_obj(template_actions)
    # Round-trip check: rendering with extracted values must reproduce actions.
    rendered = _render_actions(template_actions, params)
    if rendered is None or not _actions_equivalent(rendered, actions):
        return None
    return {"regex": pattern, "params": sorted(params), "actions": template_actions}


def _render_actions(template_actions: list[dict],
                    params: dict[str, str]) -> list[dict] | None:
    def render_str(text):
        def repl(m):
            idx = f"p{m.group(1)}"
            if idx not in params:
                return m.group(0)
            return params[idx]
        return _PLACEHOLDER_RE.sub(repl, text)

    def render_obj(obj):
        if isinstance(obj, str):
            return render_str(obj)
        if isinstance(obj, dict):
            return {k: render_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [render_obj(v) for v in obj]
        return obj

    try:
        return render_obj(copy.deepcopy(template_actions))
    except Exception:
        return None


def _actions_equivalent(a: list[dict], b: list[dict]) -> bool:
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x.get("kind") != y.get("kind"):
            return False
        if _json_ci(x.get("args")) != _json_ci(y.get("args")):
            return False
    return True


def _json_ci(value):
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, dict):
        return {k: _json_ci(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_json_ci(v) for v in value]
    return value


def default_recipe_path(env=None) -> Path:
    env = os.environ if env is None else env
    raw = str(env.get("OPENSKYDIVE_RECIPE_FILE", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = str(env.get("XDG_STATE_HOME", "") or "").strip()
    if base:
        root = Path(base).expanduser()
    else:
        root = Path.home() / ".local" / "state"
    return root / "openskydive" / "recipes.json"


class RecipeStore:
    """Persistent verified-recipe store (exact + parameterized templates)."""

    def __init__(self, path=None, *, enabled: bool = True,
                 max_exact: int = MAX_EXACT,
                 max_templates: int = MAX_TEMPLATES):
        self.path = Path(path) if path is not None else default_recipe_path()
        self.enabled = bool(enabled)
        self.max_exact = int(max_exact)
        self.max_templates = int(max_templates)
        self.exact: dict[str, dict] = {}
        self.templates: list[dict] = []
        self._compiled: list[tuple[dict, re.Pattern]] = []
        self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        if not self.enabled:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or data.get("version") != RECIPE_VERSION:
            return
        exact = data.get("exact")
        if isinstance(exact, dict):
            for k, v in exact.items():
                if isinstance(k, str) and isinstance(v, dict) \
                        and isinstance(v.get("actions"), list) \
                        and _safe_actions(v.get("actions")):
                    self.exact[k] = v
        templates = data.get("templates")
        if isinstance(templates, list):
            for t in templates:
                if not isinstance(t, dict) or not isinstance(t.get("regex"), str):
                    continue
                if not isinstance(t.get("actions"), list) or not _safe_actions(t["actions"]):
                    continue
                try:
                    rx = re.compile(t["regex"], re.I)
                except re.error:
                    continue
                self.templates.append(t)
                self._compiled.append((t, rx))

    def _save(self) -> None:
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": RECIPE_VERSION,
                       "exact": self.exact, "templates": self.templates}
            text = json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True)
            fd, tmp = tempfile.mkstemp(prefix=".recipes-", suffix=".json",
                                       dir=str(self.path.parent))
            try:
                os.fchmod(fd, 0o600)
            except Exception:
                pass
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except Exception:
                        pass
                os.replace(tmp, self.path)
            finally:
                try:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                except Exception:
                    pass
        except Exception:
            pass

    # -- lookup ----------------------------------------------------------
    def _actions_from(self, stored: list[dict], source_id: str):
        out: list[Action] = []
        for item in stored:
            try:
                out.append(Action(str(item["kind"]),
                                  copy.deepcopy(item.get("args") or {}),
                                  source=f"recipe:{source_id}"))
            except Exception:
                return None
        return out

    def _new_id(self, seed: str) -> str:
        return f"r-{abs(hash((seed, time.time_ns()))) % (16 ** 10):010x}"

    def lookup(self, instruction: str):
        """Return (recipe_id, [Action]) for a hit, else None."""
        if not self.enabled:
            return None
        norm = normalize_instruction(instruction)
        if not norm:
            return None
        entry = self.exact.get(norm.lower())
        if entry is not None:
            actions = self._actions_from(entry.get("actions") or [], entry.get("id", "exact"))
            if actions:
                return entry.get("id", "exact"), actions
        for tmpl, rx in self._compiled:
            m = rx.match(norm)
            if not m:
                continue
            params = {name: m.group(name) for name in tmpl.get("params") or []}
            if any(v is None for v in params.values()):
                continue
            rendered = _render_actions(tmpl.get("actions") or [], params)
            if rendered is None:
                continue
            rid = tmpl.get("id", "template")
            actions = self._actions_from(rendered, rid)
            if actions:
                return rid, actions
        return None

    # -- learning / outcomes --------------------------------------------
    def learn(self, instruction: str, actions, *, verified: bool = False) -> bool:
        """Learn from a task; refuses unless independently verified."""
        if not self.enabled or verified is not True:
            return False
        dic = _action_dicts(actions)
        if not _safe_actions(dic):
            return False
        norm = normalize_instruction(instruction)
        if not norm or len(norm) > 1200:
            return False
        # Never persist anything the redactor would scrub.
        secrets_probe = [norm]
        for item in dic:
            secrets_probe.extend(_string_values(item.get("args")))
        if _contains_secret(secrets_probe):
            return False
        now = time.time()
        key = norm.lower()
        existing = self.exact.get(key)
        if existing and existing.get("actions") == dic:
            existing["updated"] = now
        else:
            rid = existing.get("id") if existing else self._new_id(key)
            self.exact[key] = {
                "id": rid, "actions": dic, "created": now, "updated": now,
                "uses": 0, "successes": 0, "last_used": 0.0,
            }
            if len(self.exact) > self.max_exact:
                oldest = min(self.exact, key=lambda k: (
                    self.exact[k].get("last_used") or 0.0,
                    self.exact[k].get("updated") or 0.0))
                self.exact.pop(oldest, None)
        exact_id = self.exact[key].get("id")
        # Parameterized variant (skip if an equivalent regex is already stored).
        param = _build_parameterized(norm, dic)
        if param is not None:
            dup = any(t.get("regex") == param["regex"] for t in self.templates)
            if not dup:
                tid = self._new_id("tmpl:" + param["regex"])
                entry = {"id": tid, **param, "origin": exact_id,
                         "created": now, "updated": now,
                         "uses": 0, "successes": 0, "last_used": 0.0}
                self.templates.append(entry)
                try:
                    self._compiled.append((entry, re.compile(entry["regex"], re.I)))
                except re.error:
                    self.templates.pop()
                if len(self.templates) > self.max_templates:
                    old = min(self.templates, key=lambda t: (
                        t.get("last_used") or 0.0, t.get("updated") or 0.0))
                    self.templates.remove(old)
                    self._compiled = [(t, rx) for t, rx in self._compiled
                                      if t is not old]
        self._save()
        return True

    def _find(self, rid: str):
        for table in (self.exact,):
            for k, v in table.items():
                if v.get("id") == rid:
                    return ("exact", k, v)
        for t in self.templates:
            if t.get("id") == rid:
                return ("template", None, t)
        return None

    def record_success(self, rid: str) -> None:
        if not self.enabled or not rid:
            return
        found = self._find(rid)
        if found is None:
            return
        _, _, entry = found
        entry["uses"] = int(entry.get("uses", 0)) + 1
        entry["successes"] = int(entry.get("successes", 0)) + 1
        entry["last_used"] = time.time()
        self._save()

    def record_failure(self, rid: str) -> None:
        """Remove a recipe that failed verification (never replay a bad one).

        An exact recipe and its parameterized sibling share an origin id, so
        a failure removes both to avoid the sibling silently re-matching the
        same task.
        """
        if not self.enabled or not rid:
            return
        found = self._find(rid)
        if found is None:
            return
        kind, key, entry = found
        origins: set[str] = set()
        if kind == "exact" and key is not None:
            self.exact.pop(key, None)
            if entry.get("id"):
                origins.add(str(entry.get("id")))
        else:
            origin = entry.get("origin")
            if origin:
                origins.add(str(origin))
                for k in list(self.exact):
                    if self.exact[k].get("id") == origin:
                        self.exact.pop(k, None)
            self.templates = [t for t in self.templates if t is not entry]
            self._compiled = [(t, rx) for t, rx in self._compiled if t is not entry]
        if origins:
            self.templates = [t for t in self.templates
                              if str(t.get("origin")) not in origins]
            self._compiled = [(t, rx) for t, rx in self._compiled
                              if str(t.get("origin")) not in origins]
        self._save()

    def stats(self) -> dict[str, Any]:
        return {"exact": len(self.exact), "templates": len(self.templates),
                "path": str(self.path), "enabled": self.enabled}


def resolve_recipe_store(env=None) -> RecipeStore:
    """Environment-driven store resolution (disabled by OPENSKYDIVE_RECIPES=0)."""
    env = os.environ if env is None else env
    raw = str(env.get("OPENSKYDIVE_RECIPES", "")).strip().lower()
    enabled = raw not in _DISABLED
    return RecipeStore(default_recipe_path(env), enabled=enabled)


class RecipeProvider:
    """Schedule recipe actions before delegating to the real provider.

    One instance wraps a provider for one session.  The first plan call for
    an instruction consults the in-memory recipe store once; a hit schedules
    its coordinate-free actions one per call (bypassing the LLM planner),
    then returns [] so the session verifies completion.  A miss or a later
    replan (different feedback instruction) delegates straight to the inner
    provider with negligible overhead.
    """

    def __init__(self, inner, store: RecipeStore):
        self.inner = inner
        self.store = store
        self._lookup_instruction: str | None = None
        self._active_instruction: str | None = None
        self._active_id: str | None = None
        self._pending: list[Action] = []
        self._done_instruction: str | None = None
        self.last_recipe_id: str | None = None
        self.recipe_replanned = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    @property
    def name(self):
        return getattr(self.inner, "name", type(self.inner).__name__)

    def clear_caches(self) -> None:
        self._lookup_instruction = None
        self._active_instruction = None
        self._active_id = None
        self._pending = []
        self._done_instruction = None
        self.last_recipe_id = None
        self.recipe_replanned = False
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

    def _recipe_step(self, instruction: str):
        norm_key = normalize_instruction(instruction)
        if self._active_instruction == instruction and self._active_id:
            if self._pending:
                self.last_recipe_id = self._active_id
                return [self._pending.pop(0)]
            # Recipe plan exhausted: report done once so session verifies.
            self._done_instruction = instruction
            self._active_instruction = None
            self._active_id = None
            return []
        if self._lookup_instruction == instruction:
            return None  # already missed: delegate directly
        if self.last_recipe_id is not None:
            # A different instruction arrived after a recipe run (e.g.
            # verifier feedback): the recipe needed replanning.
            self.recipe_replanned = True
        self._lookup_instruction = instruction
        try:
            hit = self.store.lookup(instruction)
        except Exception:
            hit = None
        if not hit:
            return None
        rid, actions = hit
        if not actions:
            return None
        self._active_instruction = instruction
        self._active_id = rid
        self._pending = list(actions)
        self.last_recipe_id = rid
        self.recipe_replanned = False
        self._done_instruction = None
        return [self._pending.pop(0)]

    def _delegate(self, instruction, frame_or_frames, history, *, stream=False):
        if stream:
            fn = getattr(self.inner, "plan_stream", None)
            if callable(fn):
                return fn(instruction, frame_or_frames, history)
            frames = frame_or_frames
            frame = frames[-1] if frames else None
            return self.inner.plan(instruction, frame, history)
        return self.inner.plan(instruction, frame_or_frames, history)

    def plan(self, instruction: str, frame, history):
        step = self._recipe_step(instruction)
        if step is not None:
            return step
        return self._delegate(instruction, frame, history)

    def plan_stream(self, instruction: str, frames, history):
        step = self._recipe_step(instruction)
        if step is not None:
            return step
        return self._delegate(instruction, frames, history, stream=True)
