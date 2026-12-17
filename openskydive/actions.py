"""Desktop actions exchanged between planners (providers) and executors."""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import logging_utils as _logging_utils


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_error_text(exc: BaseException, limit: int = 300) -> str:
    try:
        text = _logging_utils.redact(f"{type(exc).__name__}: {exc}")
    except Exception:
        text = type(exc).__name__
    text = " ".join(str(text).split())
    return text[:limit]


def _log_validate_failed(kind, exc: BaseException,
                         arg_keys=None) -> None:
    if not _logging_active():
        return
    try:
        data = {
            "kind": str(kind) if kind is not None else None,
            "reason": _safe_error_text(exc),
            "error_type": type(exc).__name__,
        }
        if arg_keys is not None:
            try:
                data["arg_keys"] = sorted(str(k) for k in arg_keys)
            except Exception:
                pass
        _logging_utils.log_event(
            "action", "validate_failed", data,
            level=logging.DEBUG, component="action")
    except Exception:
        pass

KINDS = {
    "move", "click", "double_click", "right_click", "drag", "scroll",
    "type", "key", "wait", "open_app", "open_url", "annotate", "overlay_text",
    "overlay_style", "speak", "delete_file", "send_message",
    "activate_window",
}

# Bounds mirroring Freefall's line validation (findings #9/#11/#17).
MAX_TEXT_CHARS = 2000
MAX_OPEN_CHARS = 200
MAX_URL_CHARS = 2000
MAX_WAIT_SECONDS = 10.0  # Freefall MAX_WAIT_MS = 10_000
MAX_WAIT_TITLE_CHARS = 512
MAX_WAIT_PATH_CHARS = 4096
MAX_SCROLL_AMOUNT = 100

# Optional declarative readiness conditions for a wait action.  They are
# evaluated by the executor (visible window titles / filesystem paths only);
# no caller-supplied predicate is ever executed.  ``seconds`` remains the
# absolute upper bound and exact-sleep duration when no condition is given.
_WAIT_WINDOW_CONDITION_KEYS = ("until_window_title", "until_window_gone")
_WAIT_FILE_CONDITION_KEYS = ("until_file_exists", "until_file_gone")
_WAIT_CONDITION_KEYS = (
    "until_window_title", "until_window_gone",
    "until_file_exists", "until_file_gone", "until_file_min_bytes",
)

# Supported key names (case-insensitive).  Kept broad enough for existing
# aliases plus X11 keysym modifier spellings used by safety tests.
_KNOWN_KEYS = frozenset({
    # Modifiers / aliases
    "ctrl", "control", "control_l", "control_r", "ctrl_l", "ctrl_r",
    "rightctrl", "rightcontrol",
    "shift", "shift_l", "shift_r", "rightshift",
    "alt", "alt_l", "alt_r", "option", "option_l", "option_r",
    "rightalt", "rightoption",
    "super", "super_l", "super_r", "meta", "meta_l", "meta_r",
    "cmd", "command", "win", "windows", "win_l", "win_r", "logo",
    "rightwin", "rightsuper", "rightmeta",
    "iso_level3_shift", "mode_switch", "compose", "hyper", "altgr",
    "mouse_left", "mouse_right", "mouse_middle",
    # Named keys / navigation
    "return", "enter", "escape", "esc", "tab", "space", "spacebar",
    "backspace", "back_space", "bksp", "delete", "del", "insert", "ins",
    "home", "end", "pageup", "page_up", "pagedown", "page_down",
    "prior", "next", "up", "down", "left", "right",
    "capslock", "caps_lock", "numlock", "num_lock",
    "scrolllock", "scroll_lock", "print", "printscreen", "print_screen",
    "sysrq", "pause", "break", "menu", "contextmenu", "apps",
    "iso_left_tab",
    # Punctuation / named symbols
    "plus", "minus", "comma", "period", "dot", "slash", "backslash",
    "semicolon", "apostrophe", "quote", "grave", "backtick", "equal",
    "equals", "underscore", "colon", "exclamation", "question", "at",
    "numbersign", "dollar", "percent", "asciicircum", "ampersand",
    "asterisk", "parenleft", "parenright", "less", "greater", "bar",
    "tilde", "quotedbl", "bracketleft", "bracketright", "braceleft",
    "braceright", "minus", "kp_enter", "kp_add", "kp_subtract",
    "kp_multiply", "kp_divide", "kp_decimal", "kp_equal",
    "kp_0", "kp_1", "kp_2", "kp_3", "kp_4",
    "kp_5", "kp_6", "kp_7", "kp_8", "kp_9",
})


def is_supported_key(key) -> bool:
    """True when *key* is a known key name, F1..F24, or single printable."""
    if not isinstance(key, str) or not key:
        return False
    low = key.lower()
    if low in _KNOWN_KEYS:
        return True
    if len(low) == 2 and low[0] == "f" and low[1].isdigit() and 1 <= int(low[1]) <= 9:
        return True
    if low.startswith("f") and low[1:].isdigit():
        num = int(low[1:])
        return 1 <= num <= 24
    if len(key) == 1 and key.isprintable() and not key.isspace():
        return True
    return False


def _valid_text(value, *, field_name: str = "text") -> None:
    if not isinstance(value, str):
        raise TypeError(f"action {field_name} must be a str, got {value!r}")
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError(
            f"action {field_name} too long (max {MAX_TEXT_CHARS} chars)")
    for ch in value:
        if ch in ("\n", "\t"):
            continue
        if ord(ch) == 0 or not ch.isprintable():
            raise ValueError(
                f"action {field_name} contains control/invalid character "
                f"{ch!r}")


def _has_control_char(value: str) -> bool:
    for ch in value:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            return True
        if unicodedata.category(ch).startswith("C"):
            return True
    return False


_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def validate_url(value) -> str:
    """Validate and normalize an ``open_url`` target.

    Only absolute ``http``/``https`` URLs with a valid host are accepted.
    Schemes such as ``javascript:``, ``file:`` and ``data:``, embedded
    credentials, whitespace/control characters and malformed hosts/ports
    are rejected with a clear error instead of being passed to a browser.
    """
    try:
        return _validate_url(value)
    except BaseException as exc:
        _log_validate_failed("open_url", exc, arg_keys=("url",))
        raise


def _validate_url(value) -> str:
    if not isinstance(value, str):
        raise TypeError(f"action url must be a str, got {value!r}")
    if _has_control_char(value):
        raise ValueError("action url contains control characters")
    url = value.strip()
    if not url:
        raise ValueError("action url must be non-empty")
    if len(url) > MAX_URL_CHARS:
        raise ValueError(f"action url too long (max {MAX_URL_CHARS} chars)")
    if any(ch.isspace() for ch in url):
        raise ValueError("action url must not contain whitespace")
    if "\\" in url:
        raise ValueError("action url must not contain backslashes")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"action url is invalid: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        shown = parts.scheme or "<missing>"
        raise ValueError(
            f"action url scheme must be http or https, got {shown!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("action url must not include credentials")
    if not host:
        raise ValueError("action url must include a valid host")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"action url has an invalid port: {port}")
    host_ascii = host.lower()
    is_ip = False
    try:
        ipaddress.ip_address(host_ascii)
        is_ip = True
    except ValueError:
        is_ip = False
    if not is_ip:
        try:
            # Accept internationalized domains by validating their IDNA
            # ASCII form.
            host_ascii = host_ascii.encode("idna").decode("ascii")
        except Exception as exc:
            raise ValueError(f"action url host is invalid: {host!r}") from exc
        if len(host_ascii) > 253:
            raise ValueError(f"action url host is too long: {host!r}")
        labels = host_ascii.rstrip(".").split(".")
        if not labels or any(not lbl for lbl in labels) or any(
                not _HOST_LABEL_RE.match(lbl) for lbl in labels):
            raise ValueError(f"action url host is invalid: {host!r}")
    return url


@dataclass
class Action:
    kind: str
    # move/click/...: x,y ints | type: text | key: keys | scroll: direction,amount
    # annotate: x,y,radius,label | open_app: app | delete_file/send_message: target/text
    # activate_window: title (substring matched case-insensitively by backends)
    # wait: seconds (cap/exact sleep) plus optional readiness conditions:
    #   until_window_title / until_window_gone: case-insensitive substring
    #       present/absent among visible window titles
    #   until_file_exists / until_file_gone: filesystem path exists/absent;
    #       until_file_min_bytes (requires until_file_exists) additionally
    #       requires size >= that many bytes
    args: dict = field(default_factory=dict)
    source: str = ""  # provider that produced it (provenance for logs)

    def __post_init__(self):
        try:
            self._validate_fields()
        except BaseException as exc:
            _log_validate_failed(self.kind, exc, arg_keys=self.args.keys()
                                 if isinstance(self.args, dict) else ())
            raise

    def _validate_fields(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown action kind: {self.kind!r}")
        if self.kind == "drag":
            # Models commonly spell drag endpoints as x2/y2 (or from_/to_);
            # normalize to the canonical x1,y1 -> x,y schema before
            # validation/execution and strip aliases so executors never
            # KeyError on a legal-looking drag.
            _aliases = (
                ("x2", "x"), ("y2", "y"), ("end_x", "x"), ("end_y", "y"),
                ("from_x", "x1"), ("from_y", "y1"),
                ("start_x", "x1"), ("start_y", "y1"),
            )
            for alias, target in _aliases:
                if alias in self.args:
                    value = self.args.pop(alias)
                    if target not in self.args:
                        self.args[target] = value
        for axis in ("x", "y", "x1", "y1"):
            if axis in self.args:
                v = self.args[axis]
                if isinstance(v, bool) or not isinstance(v, int):
                    raise TypeError(f"action {axis} must be an int, got {v!r}")
                if v < 0:
                    raise ValueError(f"action {axis} must be >= 0")
        if self.kind == "drag" and any(
                k not in self.args for k in ("x1", "y1", "x", "y")):
            raise ValueError(
                "drag action needs start coordinates x1,y1 and end "
                "coordinates x,y (or x2,y2)")
        if self.kind == "activate_window":
            title = self.args.get("title")
            if not isinstance(title, str):
                raise TypeError(f"action title must be a str, got {title!r}")
            if len(title.strip()) < 1:
                raise ValueError("action title must be non-empty")
        elif self.kind == "open_url":
            self.args["url"] = _validate_url(self.args.get("url"))
        elif self.kind == "type":
            if "text" not in self.args:
                raise ValueError("type action needs text")
            _valid_text(self.args.get("text"))
            if len(self.args.get("text")) == 0:
                raise ValueError("type action needs non-empty text")
        elif self.kind == "send_message":
            if "text" in self.args:
                text = self.args.get("text")
                _valid_text(text)
                if len(text) == 0:
                    raise ValueError("send_message text must be non-empty")
        elif self.kind == "open_app":
            app = self.args.get("app")
            if not isinstance(app, str):
                raise TypeError(f"action app must be a str, got {app!r}")
            if len(app.strip()) < 1:
                raise ValueError("action app must be non-empty")
            if len(app) > MAX_OPEN_CHARS:
                raise ValueError(
                    f"action app too long (max {MAX_OPEN_CHARS} chars)")
            if _has_control_char(app):
                raise ValueError("action app contains control characters")
        elif self.kind in ("overlay_text", "overlay_style"):
            fs = self.args.get("font_size")
            if fs is not None:
                if isinstance(fs, bool) or not isinstance(fs, (int, float)):
                    raise TypeError(
                        f"action font_size must be a number, got {fs!r}")
                if not math.isfinite(float(fs)):
                    raise ValueError("action font_size must be finite")
                if not 8 <= float(fs) <= 72:
                    raise ValueError("action font_size must be 8..72")
                self.args["font_size"] = int(fs)
            if self.kind == "overlay_text":
                to = self.args.get("timeout")
                if to is not None:
                    if isinstance(to, bool) or not isinstance(to, (int, float)):
                        raise TypeError(
                            f"action timeout must be a number, got {to!r}")
                    if not math.isfinite(float(to)):
                        raise ValueError("action timeout must be finite")
                    if not 0 <= float(to) <= 120:
                        raise ValueError("action timeout must be 0..120")
        elif self.kind == "wait":
            if "seconds" in self.args:
                secs = self.args.get("seconds")
                if isinstance(secs, bool) or not isinstance(secs, (int, float)):
                    raise TypeError(
                        f"action seconds must be a number, got {secs!r}")
                if not math.isfinite(float(secs)):
                    raise ValueError(
                        f"action seconds must be finite, got {secs!r}")
                if secs < 0:
                    raise ValueError(
                        f"action seconds must be >= 0, got {secs!r}")
                if secs > MAX_WAIT_SECONDS:
                    raise ValueError(
                        f"action seconds must be <= {MAX_WAIT_SECONDS:g}, "
                        f"got {secs!r}")
            for key in _WAIT_WINDOW_CONDITION_KEYS:
                if key in self.args:
                    title = self.args.get(key)
                    if not isinstance(title, str):
                        raise TypeError(
                            f"action {key} must be a str, got {title!r}")
                    if not title.strip():
                        raise ValueError(f"action {key} must be non-empty")
                    if len(title) > MAX_WAIT_TITLE_CHARS:
                        raise ValueError(
                            f"action {key} too long "
                            f"(max {MAX_WAIT_TITLE_CHARS} chars)")
                    if _has_control_char(title):
                        raise ValueError(
                            f"action {key} contains control characters")
            for key in _WAIT_FILE_CONDITION_KEYS:
                if key in self.args:
                    path = self.args.get(key)
                    if not isinstance(path, str):
                        raise TypeError(
                            f"action {key} must be a str, got {path!r}")
                    if not path.strip():
                        raise ValueError(f"action {key} must be non-empty")
                    if len(path) > MAX_WAIT_PATH_CHARS:
                        raise ValueError(
                            f"action {key} too long "
                            f"(max {MAX_WAIT_PATH_CHARS} chars)")
                    if "\x00" in path or _has_control_char(path):
                        raise ValueError(
                            f"action {key} contains control characters")
            if "until_file_min_bytes" in self.args:
                if "until_file_exists" not in self.args:
                    raise ValueError(
                        "action until_file_min_bytes requires "
                        "until_file_exists")
                min_bytes = self.args.get("until_file_min_bytes")
                if isinstance(min_bytes, bool) or not isinstance(
                        min_bytes, int):
                    raise TypeError(
                        "action until_file_min_bytes must be an int, "
                        f"got {min_bytes!r}")
                if min_bytes < 0:
                    raise ValueError(
                        "action until_file_min_bytes must be >= 0, "
                        f"got {min_bytes!r}")
            for key in self.args:
                if (isinstance(key, str) and key.startswith("until_")
                        and key not in _WAIT_CONDITION_KEYS):
                    raise ValueError(
                        f"unsupported wait condition: {key!r}")
        elif self.kind == "key":
            keys = self.args.get("keys", None)
            key_field = self.args.get("key", None)
            if "keys" not in self.args and isinstance(key_field, str) \
                    and "+" in key_field:
                _parts = [p.strip() for p in key_field.split("+") if p.strip()]
                if len(_parts) > 1:
                    self.args["keys"] = _parts
                    keys = _parts
                    key_field = None
            if "keys" in self.args:
                if isinstance(keys, (list, tuple)):
                    # Models sometimes emit one chord string per item
                    # (keys=["ctrl+l"]); split it into real key names so
                    # the action is valid and executed as intended.
                    _expanded = []
                    _changed = False
                    for _item in keys:
                        if isinstance(_item, str) and "+" in _item:
                            _parts = [p.strip() for p in _item.split("+")
                                      if p.strip()]
                            if len(_parts) > 1:
                                _expanded.extend(_parts)
                                _changed = True
                                continue
                        _expanded.append(_item)
                    if _changed:
                        self.args["keys"] = _expanded
                        keys = _expanded
                    if len(keys) == 0 and not key_field:
                        raise ValueError("key chord must be non-empty")
                    for item in keys:
                        if isinstance(item, str):
                            if not is_supported_key(item):
                                raise ValueError(f"unsupported key: {item!r}")
                        elif isinstance(item, (list, tuple, dict)):
                            # Legacy malformed nested schemas are left for
                            # SafetyGuard to classify as risky (existing
                            # safety tests depend on this behavior).
                            continue
                        else:
                            raise TypeError(
                                f"action key must be a str/sequence, got {item!r}")
                elif isinstance(keys, dict):
                    # Preserve legacy malformed schema pass-through.
                    pass
                else:
                    raise TypeError(
                        f"action keys must be a list or tuple, got {keys!r}")
            elif key_field is None:
                raise ValueError("key action needs keys")
            if isinstance(key_field, str) and not is_supported_key(key_field):
                raise ValueError(f"unsupported key: {key_field!r}")
        elif self.kind == "scroll":
            if "amount" in self.args:
                amount = self.args.get("amount")
                if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                    raise TypeError(
                        f"action scroll amount must be a number, got {amount!r}")
                if not math.isfinite(float(amount)):
                    raise ValueError(
                        f"action scroll amount must be finite, got {amount!r}")
                clamped = int(amount)
                if clamped < 0:
                    clamped = 0
                elif clamped > MAX_SCROLL_AMOUNT:
                    clamped = MAX_SCROLL_AMOUNT
                self.args["amount"] = clamped

    @classmethod
    def from_dict(cls, data: dict, source: str = "") -> "Action":
        if isinstance(data, dict) and "kind" not in data and len(data) == 1:
            only_kind, only_args = next(iter(data.items()))
            # Accept the common single-key model variant
            # {"click": {"x": 1, "y": 2}} / {"key": {"keys": ["ctrl", "l"]}}
            # as {"kind": "click", ...} when the kind is known and value is
            # an object. Unknown keys still fail validation below.
            if isinstance(only_kind, str) and only_kind in KINDS:
                if isinstance(only_args, dict):
                    merged = dict(only_args)
                elif isinstance(only_args, (list, tuple)):
                    if (only_kind in ("move", "click", "double_click",
                                      "right_click")
                            and len(only_args) == 2
                            and all(isinstance(v, (int, float))
                                    and not isinstance(v, bool)
                                    for v in only_args)):
                        merged = {"x": only_args[0], "y": only_args[1]}
                    else:
                        merged = {"keys": list(only_args)}
                elif isinstance(only_args, (str, int, float)) \
                        and not isinstance(only_args, bool):
                    if only_kind == "wait" and isinstance(only_args, (int, float)):
                        merged = {"seconds": only_args}
                    elif only_kind in ("type", "speak", "overlay_text"):
                        merged = {"text": str(only_args)}
                    elif only_kind == "open_url":
                        merged = {"url": str(only_args)}
                    elif only_kind == "open_app":
                        merged = {"app": str(only_args)}
                    elif only_kind == "activate_window":
                        merged = {"title": str(only_args)}
                    elif only_kind == "key":
                        merged = {"keys": str(only_args).split("+")}
                    elif only_kind == "scroll":
                        merged = {"direction": str(only_args)}
                    elif only_kind == "annotate":
                        merged = {"label": str(only_args)}
                    else:
                        merged = None
                else:
                    merged = None
                if merged is not None:
                    return cls.from_dict({"kind": only_kind, **merged},
                                         source=source)
        if not isinstance(data, dict) or "kind" not in data:
            exc = ValueError(
                f"action must be an object with 'kind', got {data!r}")
            _log_validate_failed(
                data.get("kind") if isinstance(data, dict) else None,
                ValueError("action must be an object with 'kind'"))
            raise exc
        args = {k: v for k, v in data.items() if k != "kind"}
        return cls(kind=str(data["kind"]), args=args, source=source)

    @classmethod
    def from_json(cls, data, source: str = "") -> "Action":
        """Parse one action object from a JSON string/bytes payload."""
        if isinstance(data, (bytes, bytearray)):
            data = data.decode()
        if not isinstance(data, str):
            exc = ValueError(
                f"action JSON must be a string, got {data!r}")
            _log_validate_failed(
                None, ValueError("action JSON must be a string"))
            raise exc
        try:
            parsed = json.loads(data)
        except Exception as exc:
            wrapped = ValueError(f"invalid action JSON: {exc}")
            _log_validate_failed(None, wrapped)
            raise wrapped from exc
        return cls.from_dict(parsed, source=source)

    def to_dict(self) -> dict:
        return {"kind": self.kind, **self.args}

    def describe(self) -> str:
        bits = " ".join(f"{k}={v!r}" for k, v in sorted(self.args.items()))
        return f"{self.kind} {bits}".strip()
