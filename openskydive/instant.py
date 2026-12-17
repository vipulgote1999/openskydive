"""Instant commands: a small conservative English grammar matched before
any model call (inspired by Freefall's instant.py, reimplemented for
OpenSkydive's action model).

Examples:
    scroll down 4          -> scroll down 4 notches
    scroll down a page     -> scroll down 7 notches
    next tab / zoom in     -> key ctrl+Tab / ctrl+=
    press ctrl+l           -> key ctrl+l
    type "hello world"     -> type hello world
    open Calculator        -> open_app Calculator
    click / double click   -> click at the current pointer
    again / a little more  -> repeat the last scroll within 15 seconds

Anything that looks like a task ("open the settings and turn on dark
mode", "type a reply to Anna") returns None and goes to the planner.
The actions still pass through the session's safety guard, execution
mode and input backend exactly like planned actions.
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from . import logging_utils as _logging
from .actions import Action

REPEAT_WINDOW_S = 15.0
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
PAGE_NOTCHES = 7
MAX_PAGES = 10
MAX_TYPE_CHARS = 1000
MAX_OPEN_CHARS = 60
MAX_KEYS = 5
PLATFORM = "linux"

_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]",
    re.I,
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(
    r"^(?:please\s+|hey\s+skydive[,\s]+|skydive[,\s]+|can you\s+|could you\s+)+", re.I
)
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?"
    r"|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_UNDO_PHRASES = frozenset({"undo", "undo that", "take that back"})
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|an|one|two|three|four|five|\d{1,2})\s+"
    r"(?:full\s+|whole\s+|entire\s+)?)(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(
    r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$", re.I
)
_TAB = re.compile(
    r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I
)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(
    r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I
)
_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)

_MODIFIERS = {
    "cmd": "super",
    "command": "super",
    "meta": "super",
    "super": "super",
    "win": "super",
    "windows": "super",
    "rightwin": "super",
    "rightsuper": "super",
    "rightmeta": "super",
    "ctrl": "ctrl",
    "control": "ctrl",
    "rightctrl": "ctrl",
    "rightcontrol": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "rightalt": "alt",
    "rightoption": "alt",
    "shift": "shift",
    "rightshift": "shift",
}
_MODIFIER_KEYS = frozenset(_MODIFIERS.values())
_KEY_NAMES = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "spacebar": "space",
    "backspace": "BackSpace",
    "back_space": "BackSpace",
    "bksp": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "plus": "+",
    "comma": ",",
    "backtick": "`",
    "grave": "`",
    "period": ".",
    "dot": ".",
    "slash": "/",
    "minus": "-",
    "semicolon": ";",
    "apostrophe": "'",
    "quote": "'",
    "equal": "=",
    "equals": "=",
    "underscore": "_",
}
_QUOTE_PAIRS = {'"': '"', "'": "'", "“": "”", "‘": "’"}
_FKEY = re.compile(r"^f(?:[0-9]|1[0-9]|2[0-4])$")


@dataclass(frozen=True)
class Intent:
    kind: str  # scroll | press | click | type | open | repeat | undo
    text: str = ""
    keys: tuple[str, ...] = ()
    direction: str = "down"
    amount: int = DEFAULT_NOTCHES
    button: str = "left"
    count: int = 1
    scale: float = 1.0


def _log(event: str, data: dict | None = None, *, level: str = "DEBUG") -> None:
    """Log an instant-grammar event; never disturb normal execution."""
    try:
        if (
            level in ("WARNING", "ERROR")
            and _logging.get_logging_state() is None
        ):
            return
        _logging.log_event("instant", event, data or {}, level=level)
    except Exception:
        pass


def _instruction_fields(raw: object) -> dict:
    if not isinstance(raw, str):
        return {"instruction_type": type(raw).__name__}
    fields: dict = {"instruction_chars": len(raw)}
    # Full instruction text follows the body-capture policy and is only
    # included for bounded, reasonable-sized inputs.
    if _logging.bodies_enabled() and len(raw) <= 2000:
        fields["instruction"] = raw
    return fields


def _intent_fields(intent: "Intent") -> dict:
    data = {
        "kind": intent.kind,
        "direction": intent.direction,
        "amount": intent.amount,
        "button": intent.button,
        "count": intent.count,
        "scale": intent.scale,
    }
    if intent.keys:
        data["keys"] = list(intent.keys)
    if intent.text:
        data["text_chars"] = len(intent.text)
        if _logging.bodies_enabled():
            data["text"] = intent.text
    return data


def _miss(raw: object, reason: str, *, platform: str, app: str | None,
          **extra) -> None:
    data = {"reason": reason, "platform": platform}
    if app is not None:
        data["app"] = app
    data.update(_instruction_fields(raw))
    data.update(extra)
    _log("miss", data, level="DEBUG")
    return None


def _matched(intent: "Intent", raw: str, *, platform: str,
             app: str | None) -> "Intent":
    data = {"platform": platform}
    if app is not None:
        data["app"] = app
    data.update(_instruction_fields(raw))
    data.update(_intent_fields(intent))
    _log("matched", data, level="INFO")
    return intent


def _safe_action(intent: Intent, action: Action) -> dict:  # noqa: ARG001
    args = dict(action.args)
    if not _logging.bodies_enabled():
        if isinstance(args.get("text"), str):
            args["text_chars"] = len(args.pop("text"))
        if isinstance(args.get("app"), str):
            args["app_chars"] = len(args.pop("app"))
    return {"kind": action.kind, "args": args}


def _action_summary(action: Action, safe_args: dict) -> str:
    bits = " ".join(f"{k}={v!r}" for k, v in sorted(safe_args.items()))
    return f"{action.kind} {bits}".strip()


def _planned(intent: Intent, actions: list[Action]) -> list[Action]:
    safe_actions = [_safe_action(intent, action) for action in actions]
    data = {
        "intent_kind": intent.kind,
        "action_count": len(actions),
        "actions": safe_actions,
        "action_summaries": [
            _action_summary(action, entry["args"])
            for action, entry in zip(actions, safe_actions)
        ],
    }
    _log("planned", data, level="INFO")
    return actions


def _plan_empty(intent: Intent, reason: str, **extra) -> list[Action]:
    data = {
        "reason": reason,
        "intent_kind": getattr(intent, "kind", None),
    }
    data.update(extra)
    _log("plan_empty", data, level="DEBUG")
    return []


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] in _QUOTE_PAIRS and s[-1] == _QUOTE_PAIRS[s[0]]:
        return s[1:-1]
    return None


def _normalize_key(token: str) -> str | None:
    token = token.strip()
    if not token:
        return None
    low = token.lower()
    if low in _MODIFIERS:
        return _MODIFIERS[low]
    if low in _KEY_NAMES:
        return _KEY_NAMES[low]
    if _FKEY.match(low):
        return low.upper()
    if len(token) == 1 and token.isprintable() and not token.isspace():
        return low if token.isalnum() else token
    # Unknown words are not keys: "press the button" / "press save"
    # must fall through to the planner instead of becoming a chord.
    return None


def _parse_chord(rest: str, platform: str) -> tuple[str, ...] | None:
    chord = re.sub(r"^(?:the\s+)", "", rest.strip(), flags=re.I)
    chord = re.sub(r"\s+(?:key|keys)$", "", chord, flags=re.I).strip()
    if not chord:
        return None
    # Normalize spacing around '+': "press ctrl + +" == "press ctrl++".
    chord = re.sub(r"\s*\+\s*", "+", chord).strip()
    if chord == "+":
        words = ["+"]
    elif chord.endswith("++"):
        # A trailing "++" is a literal '+' key (e.g. press cmd++).
        base = chord[:-2].strip()
        if not base:
            return None
        parts = [p.strip() for p in base.split("+")]
        if any(not p for p in parts):
            return None
        words = parts + ["+"]
    elif "+" in chord:
        words = [p.strip() for p in chord.split("+")]
        if any(not p for p in words):
            return None
    else:
        words = chord.split()
    if not words or len(words) > MAX_KEYS:
        return None
    keys = []
    for word in words:
        key = _normalize_key(word)
        if key is None:
            return None
        keys.append(key)
    if platform == "macos":
        keys = ["super" if k == "super" else k for k in keys]
    return tuple(keys)


def _chord_args(keys: tuple[str, ...]) -> tuple[list[str], str]:
    """Split a canonical chord into (modifiers, key) for the safety
    action schema while preserving the ordered `keys` list for backends."""
    mods: list[str] = []
    non_mods: list[str] = []
    for key in keys:
        if key in _MODIFIER_KEYS:
            mods.append(key)
        else:
            non_mods.append(key)
    if non_mods:
        key = non_mods[-1]
    elif mods:
        key = mods.pop()
    else:
        key = ""
    return mods, key


def match(
    text: str,
    *,
    last_scroll: tuple[float, str, int] | None = None,
    now: float | None = None,
    platform: str = PLATFORM,
    app: str | None = None,
) -> Intent | None:
    """Match an instant command. Returns None when the text should go to
    the planner. `last_scroll` is (time, direction, amount) of the last
    scroll in this session, used by "again" / "a little more"."""
    if not isinstance(text, str):
        return _miss(text, "non_string", platform=platform, app=app)
    raw = text.strip()
    if not raw:
        return _miss(text, "empty", platform=platform, app=app)
    if "\n" in raw or "\r" in raw:
        return _miss(text, "multiline", platform=platform, app=app)
    if len(raw) > 400:
        return _miss(text, "too_long", platform=platform, app=app,
                     max_chars=400)
    request = _POLITE.sub("", raw)
    m = _PLEASE_SUFFIX.search(request)
    if m:
        request = request[: m.start()].rstrip().removesuffix(",")
    normalized = (request.replace("’", "'").replace("‘", "'")
                  .replace("“", '"').replace("”", '"').strip())
    normalized = unicodedata.normalize("NFC", normalized)
    s = normalized.rstrip(" .!").strip()
    if not s:
        return _miss(text, "empty_after_normalize", platform=platform,
                     app=app)
    low = s.lower()

    # undo: only the standalone phrase, never prose containing "undo".
    undo_phrase = " ".join(re.sub(r"[.!?,;:]+$", "", low).split())
    if undo_phrase in _UNDO_PHRASES:
        keys = ("super", "z") if platform == "macos" else ("ctrl", "z")
        return _matched(Intent("undo", keys=keys), text,
                        platform=platform, app=app)

    # type: quoted text is always literal; unquoted must not read like a task.
    m_type = re.match(r"^type\s+(.*)$", s, re.I)
    if m_type:
        rest = m_type.group(1).strip()
        if not rest:
            return _miss(text, "type_missing_text", platform=platform,
                         app=app)
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            if _ARTICLE.match(rest) or _TASKY.search(rest):
                return _miss(text, "type_task_like", platform=platform,
                             app=app)
            body = rest
        if (not body or len(body) > MAX_TYPE_CHARS or "\n" in body
                or "\r" in body or not body.isprintable()):
            return _miss(text, "type_invalid", platform=platform, app=app,
                         body_chars=len(body))
        return _matched(Intent("type", text=body), text,
                        platform=platform, app=app)

    # open app: open <name> [app|application] / open the <name>
    m_open = re.fullmatch(r"open\s+(.+)", s, re.I)
    if m_open:
        rest = m_open.group(1).strip()
        q = _quoted(rest)
        name = (q if q is not None else rest).strip()
        name = re.sub(r"^(the|my)\s+", "", name, flags=re.I).strip()
        name = re.sub(r"\s+(app|application)$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or re.search(r"\b(folder|directory|file|page|tab|window|url|website|link)\b", name, re.I)
            or name.lower() in {"it", "this", "that", "up"}
        ):
            return _miss(text, "open_rejected", platform=platform, app=app,
                         name_chars=len(name))
        return _matched(Intent("open", text=name), text,
                        platform=platform, app=app)

    m = _SCROLL.match(low)
    if m:
        direction = "down" if m.group(1) == "down" else "up"
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return _miss(text, "scroll_out_of_range", platform=platform,
                             app=app, requested=notches, max_amount=MAX_NOTCHES)
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return _matched(Intent("scroll", direction=direction, amount=notches),
                        text, platform=platform, app=app)

    m = _PAGE_SCROLL.match(low)
    if m:
        direction = "down" if m.group(1) == "down" else "up"
        if m.group(2):
            pages = 0.5
        else:
            pages = float(_NUM.get(m.group(3).lower()) or int(m.group(3)))
            if not 1 <= pages <= MAX_PAGES:
                return _miss(text, "page_scroll_out_of_range",
                             platform=platform, app=app, requested=pages,
                             max_pages=MAX_PAGES)
        return _matched(Intent("scroll", direction=direction,
                               amount=max(1, int(round(pages * PAGE_NOTCHES)))),
                        text, platform=platform, app=app)

    m = _PAGE_KEY.match(low)
    if m:
        return _matched(
            Intent("scroll", direction="down" if m.group(1) == "down" else "up",
                   amount=PAGE_NOTCHES),
            text, platform=platform, app=app)

    if _ANOTHER_PAGE.match(low):
        if last_scroll is not None and now is not None:
            t, direction, amount = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and amount > 0:
                return _matched(
                    Intent("repeat", direction=direction, amount=amount),
                    text, platform=platform, app=app)
        return _matched(Intent("scroll", direction="down", amount=PAGE_NOTCHES),
                        text, platform=platform, app=app)

    m = _TAB.match(low)
    if m:
        mod = "super" if platform == "macos" else "ctrl"
        keys = (mod, "Tab") if m.group(1).lower() == "next" else (mod, "shift", "Tab")
        return _matched(Intent("press", keys=keys), text,
                        platform=platform, app=app)

    m = _ZOOM.match(low)
    if m:
        mod = "super" if platform == "macos" else "ctrl"
        return _matched(
            Intent("press", keys=(mod, "=" if m.group(1).lower() == "in" else "-")),
            text, platform=platform, app=app)

    # Try the un-stripped text first: a trailing "." or "+" can be the key
    # itself ("press cmd+.", "press cmd++"). Fall back to the punctuation-
    # stripped form for ordinary sentence periods/exclamations.
    m_press = re.match(r"^press\s+(.*)$", normalized, re.I)
    if m_press:
        rest = m_press.group(1).strip()
        keys = _parse_chord(rest, platform)
        if keys is None and normalized != s:
            m_press = re.match(r"^press\s+(.*)$", s, re.I)
            if m_press:
                keys = _parse_chord(m_press.group(1).strip(), platform)
        if keys is None:
            return _miss(text, "press_unparseable", platform=platform, app=app)
        return _matched(Intent("press", keys=keys), text,
                        platform=platform, app=app)

    m = _CLICK.match(low)
    if m:
        modifier = (m.group(1) or "").lower()
        if modifier == "double":
            return _matched(Intent("click", count=2), text,
                            platform=platform, app=app)
        if modifier == "right":
            return _matched(Intent("click", button="right"), text,
                            platform=platform, app=app)
        return _matched(Intent("click"), text, platform=platform, app=app)

    m = _REPEAT.match(low)
    if m:
        if last_scroll is None or now is None:
            return _miss(text, "repeat_without_scroll", platform=platform,
                         app=app)
        t, direction, amount = last_scroll
        age = now - t
        if 0 <= age <= REPEAT_WINDOW_S and amount > 0:
            scale = 0.5 if m.group(2) else 1.0
            return _matched(
                Intent("repeat", direction=direction, amount=amount,
                       scale=scale),
                text, platform=platform, app=app)
        reason = ("repeat_no_amount" if amount <= 0 else "repeat_expired")
        return _miss(text, reason, platform=platform, app=app,
                     age_s=age, amount=amount)
    return _miss(text, "no_match", platform=platform, app=app)


def plan(intent: Intent, width: int, height: int,
         pointer: tuple[int, int] | None = None) -> list[Action]:
    """Turn a matched Intent into OpenSkydive Actions, or [] when it
    cannot be executed on this frame (e.g. click without a pointer)."""
    if width <= 0 or height <= 0:
        return _plan_empty(intent, "invalid_frame_dimensions",
                           width=width, height=height)
    source = "instant"
    if intent.kind == "scroll":
        amount = max(1, min(MAX_NOTCHES * 2, int(intent.amount)))
        return _planned(intent, [
            Action("scroll", {"direction": intent.direction, "amount": amount}, source)
        ])
    if intent.kind == "repeat":
        amount = max(1, int(round(intent.amount * intent.scale)))
        return _planned(intent, [
            Action("scroll", {"direction": intent.direction, "amount": amount}, source)
        ])
    if intent.kind == "press":
        if not intent.keys:
            return _plan_empty(intent, "empty_keys")
        keys = list(intent.keys)
        modifiers, key = _chord_args(tuple(keys))
        return _planned(intent, [Action("key", {
            "keys": keys,
            "modifiers": modifiers,
            "key": key,
        }, source)])
    if intent.kind == "undo":
        keys = list(intent.keys) or ["ctrl", "z"]
        return _planned(intent, [Action("key", {"keys": keys}, source)])
    if intent.kind == "type":
        return _planned(intent, [Action("type", {"text": intent.text}, source)])
    if intent.kind == "open":
        return _planned(intent, [Action("open_app", {"app": intent.text}, source)])
    if intent.kind == "click":
        if pointer is None:
            return _plan_empty(intent, "no_pointer", width=width, height=height)
        x, y = int(pointer[0]), int(pointer[1])
        if not (0 <= x < width and 0 <= y < height):
            return _plan_empty(intent, "pointer_out_of_bounds", x=x, y=y,
                               width=width, height=height)
        if intent.count >= 2:
            return _planned(intent, [
                Action("double_click", {"x": x, "y": y}, source)
            ])
        if intent.button == "right":
            return _planned(intent, [
                Action("right_click", {"x": x, "y": y}, source)
            ])
        return _planned(intent, [Action("click", {"x": x, "y": y}, source)])
    return _plan_empty(intent, "unsupported_intent_kind")


def instant_actions(
    text: str,
    *,
    width: int,
    height: int,
    pointer: tuple[int, int] | None = None,
    last_scroll: tuple[float, str, int] | None = None,
    now: float | None = None,
    platform: str = PLATFORM,
    app: str | None = None,
) -> tuple[list[Action], Intent] | None:
    intent = match(text, last_scroll=last_scroll, now=now, platform=platform, app=app)
    if intent is None:
        return None
    actions = plan(intent, width, height, pointer)
    if not actions:
        return None
    return actions, intent
