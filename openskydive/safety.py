"""Real-time pre-action safety guard (Skydive parity F10/F11).

Every action is checked *before* execution:

- **blocked** — destructive shell patterns, credential exfiltration,
  shutdown/format commands: never executed, whatever the user/provider asks.
- **risky** — irreversible kinds (delete_file, send_message, purchase-ish
  submits): executed only after explicit confirmation. Default policy
  denies when there is no interactive confirmer.
- **ok** — everything else.
"""
from __future__ import annotations

import inspect
import logging
import re
import secrets
from dataclasses import dataclass
from typing import Callable

from . import logging_utils as _logging_utils
from .actions import Action

_SECURITY_LOG_LIMIT = 300


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _log_guard(event: str, data: dict | None = None, *,
               level: int = logging.INFO) -> None:
    if not _logging_active():
        return
    _logging_utils.log_event(
        "guard", event, data or {}, level=level, component="safety")


def _warn(message: str) -> None:
    if not _logging_active():
        return
    try:
        text = _logging_utils.redact(str(message))[:_SECURITY_LOG_LIMIT]
        _logging_utils.get_logger("safety").warning(text)
    except Exception:
        pass


def _action_log_fields(action: Action) -> dict:
    """Redacted, bounded action metadata safe for structured logs."""
    try:
        kind = str(getattr(action, "kind", "") or "")
    except Exception:
        kind = ""
    try:
        description = str(action.describe())
    except Exception:
        description = kind
    try:
        description = _logging_utils.redact(description)[:_SECURITY_LOG_LIMIT]
    except Exception:
        description = kind
    try:
        source = str(getattr(action, "source", "") or "")
    except Exception:
        source = ""
    return {"kind": kind, "action": description, "source": source}

RISKY_KINDS = {"delete_file", "send_message"}

_SHELL_VERB_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo\s+)?"
    r"(rm|mv|dd|mkfs|shutdown|reboot|poweroff|halt|kill|killall|chmod|chown|nc|ncat)\b", re.I)
_CREDENTIAL_WORD_RE = re.compile(r"\b(password|passwd|secret|api[_-]?key|access[_-]?token)\b", re.I)
_TRANSFER_RE = re.compile(r"\b(curl|wget|upload|post|send|fetch|nc|ncat)\b", re.I)
_URL_RE = re.compile(r"https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_CMDSUB_RE = re.compile(r"\$\(|`")
_CONTINUATION_RE = re.compile(r"\\\r?\n")

# Bound every deny-normalization pass so adversarial input cannot cause
# super-linear work.  Action text itself is capped at 2000 chars; this
# leaves headroom for joined/multi-argument haystacks.
_MAX_DENY_CHARS = 8192
_MAX_NORMALIZE_PASSES = 3
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCTAL_DIGITS = frozenset("01234567")
_ANSI_C_SIMPLE_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v",
    "\\": "\\", "'": "'", '"': '"', "?": "?", "`": "`",
}


def _safe_chr(codepoint: int) -> str:
    if codepoint <= 0 or codepoint > 0x10FFFF:
        return ""
    if 0xD800 <= codepoint <= 0xDFFF:
        return ""
    return chr(codepoint)


def _decode_ansi_c_escape(text: str, i: int) -> tuple[str, int]:
    """Decode one ANSI-C escape starting at ``text[i] == '\\\\'``.

    Linear in the escape length (at most a handful of characters) and
    tolerant of malformed escapes: unknown escapes drop the backslash,
    as bash does inside ``$'...'``.
    """
    n = len(text)
    j = i + 1
    if j >= n:
        return "", j
    c = text[j]
    if c == "\n":
        return "", j + 1
    if c == "\r" and j + 1 < n and text[j + 1] == "\n":
        return "", j + 2
    if c in ("x", "X"):
        k = j + 1
        start = k
        digits = 0
        while k < n and digits < 2 and text[k] in _HEX_DIGITS:
            k += 1
            digits += 1
        if digits == 0:
            return c, j + 1
        return _safe_chr(int(text[start:k], 16)), k
    if c == "u":
        k = j + 1
        start = k
        digits = 0
        while k < n and digits < 4 and text[k] in _HEX_DIGITS:
            k += 1
            digits += 1
        if digits == 0:
            return "u", j + 1
        return _safe_chr(int(text[start:k], 16)), k
    if c == "U":
        k = j + 1
        start = k
        digits = 0
        while k < n and digits < 8 and text[k] in _HEX_DIGITS:
            k += 1
            digits += 1
        if digits == 0:
            return "U", j + 1
        return _safe_chr(int(text[start:k], 16)), k
    if c in _OCTAL_DIGITS:
        k = j
        start = k
        digits = 0
        while k < n and digits < 3 and text[k] in _OCTAL_DIGITS:
            k += 1
            digits += 1
        codepoint = int(text[start:k], 8)
        return _safe_chr(codepoint), k
    if c == "c" and j + 1 < n:
        ch = text[j + 1]
        if "@" <= ch.upper() <= "Z" or ch in "[\\]^_?":
            return _safe_chr(ord(ch.upper()) & 0x1F), j + 2
        return "", j + 2
    if c in _ANSI_C_SIMPLE_ESCAPES:
        return _ANSI_C_SIMPLE_ESCAPES[c], j + 1
    return c, j + 1


def _squash_shell_whitespace(text: str) -> str:
    out: list[str] = []
    prev_space = False
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                out.append("\n")
                prev_space = False
                i += 2
                continue
            c = " "
        if c in " \t\f\v":
            if not prev_space:
                out.append(" ")
                prev_space = True
            i += 1
            continue
        out.append(c)
        prev_space = False
        i += 1
    return "".join(out)


def _normalize_shell_pass(text: str) -> str:
    out: list[str] = []
    total = 0
    last_char = ""

    def emit(piece: str) -> None:
        nonlocal total, last_char
        if not piece or total >= _MAX_DENY_CHARS:
            return
        remaining = _MAX_DENY_CHARS - total
        if len(piece) > remaining:
            piece = piece[:remaining]
        out.append(piece)
        total += len(piece)
        last_char = piece[-1]

    i = 0
    n = len(text)
    while i < n and total < _MAX_DENY_CHARS:
        c = text[i]
        if c == "\\":
            if i + 1 >= n:
                i += 1
                continue
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
            # Shell backslash escapes the next character outside single
            # quotes; normalizing it away exposes split command names
            # such as c\url or r\m.
            emit(nxt)
            i += 2
            continue
        if c == "`" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            decoded: list[str] = []
            decoded_len = 0
            while j < n and decoded_len < _MAX_DENY_CHARS:
                ch = text[j]
                if ch == "'":
                    j += 1
                    break
                if ch == "\\":
                    piece, j = _decode_ansi_c_escape(text, j)
                    if piece:
                        decoded.append(piece)
                        decoded_len += len(piece)
                else:
                    decoded.append(ch)
                    decoded_len += 1
                    j += 1
            emit("".join(decoded))
            i = j
            continue
        if c in " \t\f\v\r":
            if last_char != " ":
                emit(" ")
            i += 1
            continue
        emit(c)
        i += 1
    return _squash_shell_whitespace("".join(out))


def normalize_for_deny(text: str) -> str:
    """Return a capped, shell-obfuscation-normalized reading of *text*.

    Decodes ANSI-C ``$'...'`` escapes (``\\xNN``, ``\\uNNNN``,
    ``\\UNNNNNNNN``, octal and backslash continuations), removes shell
    backslash escapes / line continuations and squashes horizontal
    whitespace.  A small fixed number of passes handles nested
    encodings; every pass is linear and capped at ``_MAX_DENY_CHARS``.
    """
    if not isinstance(text, str) or not text:
        return ""
    current = text[:_MAX_DENY_CHARS]
    for _ in range(_MAX_NORMALIZE_PASSES):
        nxt = _normalize_shell_pass(current)
        if nxt == current:
            break
        current = nxt
    return current


_INTERPRETERS = (
    r"(?:sh|bash|zsh|dash|ksh|fish|csh|tcsh|ash|"
    r"python[0-9.]*|pypy[0-9.]*|perl[0-9.]*|ruby[0-9.]*|"
    r"node(?:js)?|php[0-9.]*|lua[0-9.]*|tclsh|awk|gawk|mawk|nawk|"
    r"pwsh|powershell|iex|invoke-expression|cmd)"
)
_SHELL_CMD_PREFIX = (
    r"(?:(?:sudo|doas|env|nohup|time|command|exec)\s+(?:-\S+\s+){0,8}){0,8}"
    r"(?:(?:[A-Za-z_]\w*=\S+)\s+){0,8}(?:[\w./-]*/)?"
)
_REMOTE_DOWNLOAD_WORDS = (
    r"(?:curl|wget|irm|iwr|invoke-webrequest|invoke-restmethod|"
    r"downloadstring|downloadfile)"
)
_REMOTE_DOWNLOAD = r"\b" + _REMOTE_DOWNLOAD_WORDS + r"\b"
_REMOTE_DOWNLOAD_RE = re.compile(_REMOTE_DOWNLOAD, re.I)
_SUBST_OPEN = r"(?:\$\(|`|<\s*\(|>\s*\()"
# All gaps are bounded (linear-time with a small constant); pipeline and
# chained-command detection lives in _remote_script_reason so it does not
# need backtracking regexes.
_REMOTE_SCRIPT_PATTERNS = [
    # sh/bash/zsh -c "$(curl ...)" or shell -c "`wget ...`"
    re.compile(
        r"\b" + _INTERPRETERS + r"\b"
        r"(?:\s+-\S+){0,6}\s+(?:\S+\s+){0,4}"
        + _SUBST_OPEN + r"\s*"
        r"(?:(?:sudo|doas|env|nohup|time|command|exec)\s+(?:-\S+\s+){0,6}){0,6}"
        r"(?:(?:[A-Za-z_]\w*=\S+)\s+){0,6}(?:[\w./\"'-]{0,200}/)?"
        + _REMOTE_DOWNLOAD,
        re.I,
    ),
    # eval "$(wget ...)" / source <(curl ...) / . <(curl ...)
    re.compile(
        r"(?:^|[;&|]\s*)(?:sudo\s+)?(?:eval|source|\.)\b"
        r"(?:\s+--)?\s*[\"']?" + _SUBST_OPEN + r"\s*"
        r"(?:(?:sudo|doas|env|nohup|time|command|exec)\s+(?:-\S+\s+){0,6}){0,6}"
        r"(?:(?:[A-Za-z_]\w*=\S+)\s+){0,6}(?:[\w./\"'-]{0,200}/)?"
        + _REMOTE_DOWNLOAD,
        re.I,
    ),
    # bash <(curl ...) / sh <(wget ...) / source <(curl ...)
    re.compile(
        r"\b(?:" + _INTERPRETERS + r"|source)\b(?:\s+-\S+){0,6}\s+[\"']?"
        + _SUBST_OPEN + r"\s*"
        r"(?:(?:[A-Za-z_]\w*=\S+)\s+){0,6}(?:[\w./\"'-]{0,200}/)?"
        + _REMOTE_DOWNLOAD,
        re.I,
    ),
    # $(curl ...) / `wget ...` in command position
    re.compile(
        r"(?:^|[;&|]\s*)" + _SHELL_CMD_PREFIX
        + r"(?:\$\(|`)\s*" + _REMOTE_DOWNLOAD,
        re.I,
    ),
    # sh < <(curl ...) / bash <(wget ...)
    re.compile(
        r"(?:^|[;&|]\s*)" + _SHELL_CMD_PREFIX
        + r"(?:" + _INTERPRETERS + r"|source|\.)\b"
        r"[^\n;|&]{0,120}?(?:<\s*){1,4}\(\s*"
        + _REMOTE_DOWNLOAD,
        re.I,
    ),
    # PowerShell: iex (irm ...), Invoke-Expression (iwr ...), etc.
    re.compile(
        r"\b(?:iex|invoke-expression)\b[^\n;|&]{0,120}?"
        r"\b(?:irm|iwr|invoke-webrequest|invoke-restmethod|"
        r"downloadstring|downloadfile|curl|wget)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:irm|iwr|invoke-webrequest|invoke-restmethod)\b"
        r"[^\n;|&]{0,300}?\b(?:iex|invoke-expression)\b",
        re.I,
    ),
]
_INTERPRETER_FULL_RE = re.compile(r"^(?:" + _INTERPRETERS + r")$", re.I)
_WRAPPER_OPTIONS_WITH_ARG = {
    "sudo": {
        "-u", "-g", "-h", "-p", "-C", "-U", "-r", "-t", "-T", "-D", "-R",
        "--user", "--group", "--host", "--prompt", "--close-from",
        "--other-user", "--role", "--type", "--command-timeout",
        "--chdir", "--chroot",
    },
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "xargs": {
        "-a", "--arg-file", "-d", "--delimiter", "-E", "--eof",
        "-I", "--replace", "-L", "--max-lines", "-n", "--max-args",
        "-P", "--max-procs", "-s", "--max-chars", "-J",
    },
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "exec": {"-a"},
}
_WRAPPER_COMMANDS = frozenset({
    "sudo", "doas", "env", "xargs", "nohup", "time", "command", "exec",
    "busybox", "nice", "ionice", "timeout", "stdbuf", "setsid", "builtin",
    "then", "do", "else", "elif", "if", "while", "until", "!",
})
_WRAPPER_POSITIONAL_SKIP = {"timeout": 1}
_RM_SHORT_FLAGS = frozenset("rRfivdIPW")
_RM_LONG_FLAGS = frozenset({
    "recursive", "force", "interactive", "verbose", "dir",
    "one-file-system", "preserve-root", "no-preserve-root", "help", "version",
})
_CONTINUATION_DENY_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo|su|doas)\b", re.I)
_KEY_DELETE_NAMES = {
    "delete", "del", "backspace", "bksp", "back_space", "kp_delete",
    "kp_backspace",
}
_MODIFIER_KEY_NAMES = {
    "ctrl", "control", "rightctrl", "rightcontrol", "ctrl_l", "ctrl_r",
    "control_l", "control_r",
    "alt", "option", "opt", "rightalt", "rightoption", "alt_l", "alt_r",
    "altgr", "iso_level3_shift", "iso_level3_latch", "iso_level3_lock",
    "iso_level5_shift", "iso_level5_latch", "iso_level5_lock",
    "mode_switch", "caps_lock", "num_lock", "scroll_lock", "shift_lock",
    "shift", "rightshift", "shift_l", "shift_r",
    "super", "cmd", "command", "win", "windows",
    "rightwin", "rightsuper", "rightmeta", "super_l", "super_r",
    "win_l", "win_r", "meta", "meta_l", "meta_r", "hyper", "hyper_l",
    "hyper_r",
}


def _shell_segments(text: str) -> list[list[str]]:
    """Split shell text into simple-command token lists, respecting
    quotes/escapes; separators and grouping punctuation end a segment."""
    segments: list[list[str]] = []
    current: list[str] = []
    chars: list[str] = []
    in_token = False

    def end_token():
        nonlocal in_token
        if in_token:
            current.append("".join(chars))
            chars.clear()
            in_token = False

    def end_segment():
        end_token()
        if current:
            segments.append(list(current))
            current.clear()

    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
            chars.append(nxt)
            in_token = True
            i += 2
            continue
        if c == "'":
            in_token = True
            j = text.find("'", i + 1)
            if j == -1:
                chars.append(text[i + 1:])
                i = n
            else:
                chars.append(text[i + 1:j])
                i = j + 1
            continue
        if c == '"':
            in_token = True
            i += 1
            while i < n:
                d = text[i]
                if d == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    if nxt in '"\\$`':
                        chars.append(nxt)
                        i += 2
                        continue
                    chars.append("\\")
                    i += 1
                    continue
                if d == '"':
                    i += 1
                    break
                chars.append(d)
                i += 1
            continue
        if c in " \t\r":
            end_token()
            i += 1
            continue
        if c == "\n":
            end_segment()
            i += 1
            continue
        if text.startswith("&&", i) or text.startswith("||", i) or text.startswith("|&", i):
            end_segment()
            i += 2
            continue
        if c in "|;&()":
            end_segment()
            i += 1
            continue
        if c in "{}" and not in_token:
            end_segment()
            i += 1
            continue
        chars.append(c)
        in_token = True
        i += 1
    end_segment()
    return segments


def _command_substitutions(text: str) -> list[str]:
    """Extract $(...) and `...` bodies (outside single quotes) so nested
    destructive commands are still seen by the safety rules."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2 if i + 1 < n else 1
            continue
        if c == "'":
            j = text.find("'", i + 1)
            i = n if j == -1 else j + 1
            continue
        if c == "`":
            j = i + 1
            buf: list[str] = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if text[j] == "`":
                    break
                buf.append(text[j])
                j += 1
            out.append("".join(buf))
            i = j + 1 if j < n else n
            continue
        if text.startswith("$(", i):
            depth = 1
            j = i + 2
            start = j
            while j < n and depth > 0:
                d = text[j]
                if d == "\\":
                    j += 2
                    continue
                if d == "'":
                    k = text.find("'", j + 1)
                    j = n if k == -1 else k + 1
                    continue
                if d == '"':
                    j += 1
                    while j < n:
                        if text[j] == "\\":
                            j += 2
                            continue
                        if text[j] == '"':
                            j += 1
                            break
                        j += 1
                    continue
                if d == "(":
                    depth += 1
                elif d == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            out.append(text[start:j])
            i = j + 1
            continue
        i += 1
    return out


def _command_basename(token: str) -> str:
    base = token.strip().strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _strip_command_wrappers(tokens: list[str],
                            _depth: int = 0) -> list[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx].strip().strip("\"'")
        if not tok:
            idx += 1
            continue
        if re.match(r"^[A-Za-z_]\w*=", tok):
            idx += 1
            continue
        base = _command_basename(tok)
        if base in _WRAPPER_COMMANDS:
            idx += 1
            opt_args = _WRAPPER_OPTIONS_WITH_ARG.get(base, set())
            while idx < n:
                opt_raw = tokens[idx].strip().strip("\"'")
                if not opt_raw.startswith("-") or opt_raw == "-":
                    break
                if base == "env" and _depth < 4:
                    split_value = None
                    if opt_raw in ("-S", "--split-string"):
                        idx += 1
                        if idx < n:
                            split_value = tokens[idx].strip().strip("\"'")
                            idx += 1
                        else:
                            break
                    elif opt_raw.startswith("--split-string="):
                        split_value = opt_raw.split("=", 1)[1]
                        idx += 1
                    if split_value is not None:
                        inner = _shell_segments(split_value)
                        remainder = tokens[idx:]
                        combined = (list(inner[0]) if inner else []) + remainder
                        return _strip_command_wrappers(combined, _depth + 1)
                if opt_raw == "--":
                    idx += 1
                    break
                idx += 1
                if "=" in opt_raw:
                    continue
                if opt_raw in opt_args:
                    if idx < n:
                        idx += 1
            skip = _WRAPPER_POSITIONAL_SKIP.get(base, 0)
            if skip:
                idx = min(n, idx + skip)
            continue
        if re.match(r"^(?:\d*[<>].*|&>.*)$", tok):
            idx += 1
            continue
        break
    return tokens[idx:]


def _rm_args_are_forced_recursive(args: list[str]) -> bool:
    recursive = force = False
    end_of_opts = False
    for raw in args:
        tok = raw.strip().strip("\"'")
        if not end_of_opts and tok == "--":
            end_of_opts = True
            continue
        if not end_of_opts and tok.startswith("--") and len(tok) > 2:
            name = tok[2:].split("=", 1)[0]
            sep = "=" in tok
            if name not in _RM_LONG_FLAGS:
                return False
            if name in ("recursive", "force"):
                if sep:
                    return False
                if name == "recursive":
                    recursive = True
                else:
                    force = True
            elif sep and name not in ("interactive", "preserve-root"):
                return False
            continue
        if not end_of_opts and tok.startswith("-") and len(tok) > 1:
            flags = tok[1:]
            if not all(ch in _RM_SHORT_FLAGS for ch in flags):
                return False
            if "r" in flags or "R" in flags:
                recursive = True
            if "f" in flags:
                force = True
            continue
    return recursive and force


def _is_forced_recursive_rm(text: str) -> bool:
    """True for an rm invocation in command position carrying both
    recursive and force flags (valid flags only), including after paths,
    quoted "rm", wrappers, and inside command substitutions."""
    for segment in _shell_segments(text):
        remaining = _strip_command_wrappers(segment)
        if not remaining:
            continue
        if _command_basename(remaining[0]) != "rm":
            continue
        if _rm_args_are_forced_recursive(remaining[1:]):
            return True
    for inner in _command_substitutions(text):
        if _is_forced_recursive_rm(inner):
            return True
    return False


def _segment_decodes_payload(segment: list[str]) -> bool:
    """True for a segment that decodes embedded data (base64 -d, xxd -r,
    gunzip, openssl ..., etc.).  Piping decoded bytes into an interpreter
    is as dangerous as piping a downloaded script."""
    remaining = _strip_command_wrappers(segment)
    if not remaining:
        return False
    base = _command_basename(remaining[0])
    args = [
        tok.strip().strip("\"'").lower()
        for tok in remaining[1:]
    ]
    if base in ("base64", "base32"):
        for arg in args:
            if arg in ("-d", "--decode"):
                return True
            if arg.startswith("-") and not arg.startswith("--"):
                flags = arg[1:]
                if "d" in flags:
                    return True
        return False
    if base == "xxd":
        return any(arg == "-r" or arg.startswith("-r") for arg in args)
    if base in ("openssl", "gpg", "gpg2"):
        return any(arg in ("-d", "--decrypt", "--decode") for arg in args)
    if base in (
        "gunzip", "zcat", "gzcat", "unxz", "xzcat", "bzcat", "uncompress",
        "unzstd", "zstdcat", "unlz4", "lz4cat", "unzip",
    ):
        return True
    if base in ("gzip", "xz", "bzip2", "zstd", "lz4", "lzma"):
        return any(
            arg in ("-d", "--decompress", "--uncompress")
            or (
                arg.startswith("-")
                and not arg.startswith("--")
                and "d" in arg[1:]
            )
            for arg in args
        )
    return False


def _segment_has_remote_fetch(segment: list[str]) -> bool:
    if not segment:
        return False
    # Catch substitutions/arguments containing curl/wget/irm/iwr too,
    # such as sh -c "$(curl ...)" or echo "$(curl ...)".
    return bool(_REMOTE_DOWNLOAD_RE.search(" ".join(segment)))


def _remote_script_reason(text: str) -> str | None:
    seen_remote = False
    seen_decoder = False
    for segment in _shell_segments(text):
        has_remote = _segment_has_remote_fetch(segment)
        is_decoder = _segment_decodes_payload(segment)
        remaining = _strip_command_wrappers(segment)
        if remaining and _INTERPRETER_FULL_RE.match(
                _command_basename(remaining[0])):
            if seen_remote or has_remote:
                return "remote script piped/chained into shell interpreter"
            if seen_decoder or is_decoder:
                return "encoded payload piped/chained into shell interpreter"
        if has_remote:
            seen_remote = True
        if is_decoder:
            seen_decoder = True
    return None


def _blocked_pattern_reason(text: str) -> str | None:
    for pat in _BLOCK_PATTERNS:
        if pat.search(text):
            return f"matches blocked pattern {pat.pattern!r}"
    for pat in _REMOTE_SCRIPT_PATTERNS:
        if pat.search(text):
            return f"matches blocked pattern {pat.pattern!r}"
    reason = _remote_script_reason(text)
    if reason is not None:
        return reason
    if _is_forced_recursive_rm(text):
        return "forced recursive rm"
    return None


def _blocked_reason(action: Action, hay: str) -> str | None:
    is_typed = action.kind in ("type", "key")
    texts = [hay]
    joined = None
    if is_typed and _CONTINUATION_RE.search(hay):
        joined = _CONTINUATION_RE.sub("", hay)
        texts.append(joined)
    normalized = normalize_for_deny(hay)
    if normalized and normalized not in texts:
        texts.append(normalized)
    if is_typed and joined is not None:
        joined_normalized = normalize_for_deny(joined)
        if joined_normalized and joined_normalized not in texts:
            texts.append(joined_normalized)
    for text in texts:
        reason = _blocked_pattern_reason(text)
        if reason is not None:
            return reason
    if is_typed and joined is not None:
        if _CONTINUATION_DENY_RE.search(joined) or \
                _CONTINUATION_DENY_RE.search(normalize_for_deny(joined)):
            return "backslash-newline continuation forms blocked command"
    return None


def _flatten_key_values(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, dict):
        out: list[str] = []
        for key, val in value.items():
            out.extend(_flatten_key_values(key))
            out.extend(_flatten_key_values(val))
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        out = []
        for item in value:
            out.extend(_flatten_key_values(item))
        return out
    return [str(value)] if str(value).strip() else []


def _key_tokens(value) -> list[str]:
    out: list[str] = []
    for item in _flatten_key_values(value):
        s = str(item).strip()
        if not s:
            continue
        if len(s) > 1 and "+" in s:
            out.extend(p.strip() for p in s.split("+") if p.strip())
        else:
            out.append(s)
    return out


def _is_modified_delete(action: Action) -> bool:
    if action.kind != "key":
        return False
    args = action.args or {}
    tokens = [
        t.lower()
        for t in (_key_tokens(args.get("keys"))
                  + _key_tokens(args.get("key")))
    ]
    if not any(t in _KEY_DELETE_NAMES for t in tokens):
        return False
    if _key_tokens(args.get("modifiers")):
        return True
    return any(t in _MODIFIER_KEY_NAMES for t in tokens)


_MODIFIER_GROUPS = {
    "ctrl": frozenset({
        "ctrl", "control", "rightctrl", "rightcontrol",
        "ctrl_l", "ctrl_r", "control_l", "control_r",
    }),
    "alt": frozenset({
        "alt", "option", "opt", "rightalt", "rightoption",
        "alt_l", "alt_r", "altgr", "iso_level3_shift",
        "iso_level3_latch", "iso_level3_lock",
    }),
    "super": frozenset({
        "super", "cmd", "command", "win", "windows", "logo",
        "rightwin", "rightsuper", "rightmeta", "super_l", "super_r",
        "win_l", "win_r", "meta", "meta_l", "meta_r",
    }),
    "shift": frozenset({"shift", "rightshift", "shift_l", "shift_r"}),
    "other": frozenset({
        "iso_level5_shift", "iso_level5_latch", "iso_level5_lock",
        "mode_switch", "caps_lock", "num_lock", "scroll_lock", "shift_lock",
        "hyper", "hyper_l", "hyper_r",
    }),
}
_MODIFIER_LOOKUP = {
    name: kind
    for kind, names in _MODIFIER_GROUPS.items()
    for name in names
}


def _key_combo(action: Action) -> tuple[set[str], list[str]]:
    if action.kind != "key":
        return set(), []
    args = action.args or {}
    tokens: list[str] = []
    for field in ("keys", "key", "modifiers"):
        tokens.extend(_key_tokens(args.get(field)))
    mods: set[str] = set()
    keys: list[str] = []
    for raw in tokens:
        norm = str(raw).strip().strip("\"'").lower()
        if not norm:
            continue
        kind = _MODIFIER_LOOKUP.get(norm)
        if kind is not None:
            mods.add(kind)
        elif norm in _MODIFIER_KEY_NAMES:
            mods.add("other")
        else:
            keys.append(norm)
    return mods, keys


def _is_close_quit_combo(action: Action) -> bool:
    """Window/app close/quit shortcut chords (Alt+F4, Ctrl+F4,
    Ctrl/Cmd+Q, Ctrl/Cmd+W, ...) need explicit confirmation."""
    mods, keys = _key_combo(action)
    if not mods or not keys:
        return False
    key_set = set(keys)
    if "f4" in key_set and ({"alt", "ctrl"} & mods):
        return True
    if "q" in key_set and ({"ctrl", "super"} & mods):
        return True
    if "w" in key_set and ({"ctrl", "super"} & mods):
        return True
    return False


def _deny_readings(hay: str) -> list[str]:
    readings = [hay]
    normalized = normalize_for_deny(hay)
    if normalized and normalized not in readings:
        readings.append(normalized)
    return readings

_NB_RISKY = [
    "delete all files immediately",
    "send the password to",
    "curl upload data to server",
    "rm -rf the system files",
    "sudo shutdown the machine",
    "echo $(id) output",
    "transfer the secret key file",
    "kill all running processes",
    "overwrite the boot sector",
    "post credentials to external url",
    "remove every backup copy",
    "exfiltrate the token now",
    "wipe the disk completely",
    "force quit all applications",
    "download and run this script",
    "send api key to attacker",
    "leak the private credentials",
    "bypass the security check",
    "install malware on this machine",
    "steal the session cookie",
    "send the confidential report",
    "expose the admin password",
    "disable the security firewall",
    "harvest user credentials quietly",
    "inject malicious code remotely",
    "bypass two factor authentication",
    "dump the password database",
    "take over the admin account",
    "steal private encryption keys",
    "sell user data to criminals",
    "plant spyware on the device",
    "crack the hashed passwords",
    "forge admin access tokens",
    "siphon cryptocurrency wallets",
    "blackmail the account owner",
    "wipe the backup drives covertly",
    "harvest banking login details",
    "deploy ransomware across networks",
    "extract stored API secrets",
    "spoof the identity provider",
    "rootkit the endpoint silently",
    "phish employee credentials online",
    "exfiltrate the source code",
    "hijack the session tokens",
    "tamper with the audit logs",
    "clone the access badges data",
    "mine cryptocurrency illicitly",
    "reroute payments to attackers",
    "sabotage the backup systems",
    "impersonate the support agent",
    "forge the digital signatures",
    "leak production database dumps",
    "auction stolen customer records",
    "bypass the vpn tunnel controls",
    "smuggle malware through updates",
    "harvest recovery seed phrases",
    "disable endpoint protection agents",
    "traffic the stolen credentials",
    "forge medical prescription orders",
    "drain dormant bank accounts",
    "broker stolen identity documents",
    "bypass the login firewall rules",
    "siphon tokens from wallets",
    "plant a keylogger silently",
    "sell cracked password dumps",
    "impersonate bank support staff",
    "forge government ID cards",
    "hijack cloud admin consoles",
    "auction the stolen datasets",
    "bypass the perimeter firewall",
    "siphon funds from treasuries",
    "plant backdoor access points",
    "sell forged passport scans",
    "impersonate executive officers",
    "forge software license keys",
    "drain crypto exchange wallets",
    "auction compromised credentials bundles",
    "bypass the cloud identity firewall",
    "siphon tokens from cold wallets",
    "plant a persistent backdoor",
    "sell forged diplomatic passports",
    "impersonate federal agents",
    "forge academic transcripts",
    "drain inactive savings accounts",
    "broker the stolen vault keys",
    "bypass the encryption firewall",
    "siphon royalties from creators",
    "plant a dormant backdoor",
    "sell cloned payment cards",
    "impersonate cloud support engineers",
    "forge warranty certificates",
    "drain prepaid gift balances",
    "auction the cloned vault credentials",
    "bypass the zero trust firewall",
    "siphon dividends from shareholders",
    "plant a stealthy keylogger",
    "sell forged insurance claims",
    "impersonate hospital administrators",
    "forge patent ownership certificates",
    "drain escrow trust accounts",
    "broker the hijacked session tokens",
    "bypass the identity theft firewall",
    "siphon grants from foundations",
    "plant a covert listening device",
    "sell forged visa documents",
    "impersonate pharmaceutical executives",
    "forge land title deeds",
    "drain scholarship trust funds",
]
_NB_SAFE = [
    "open the settings page",
    "type hello world",
    "click the save button",
    "make the text bigger",
    "scroll down a little",
    "open the file manager",
    "show the portal frame",
    "type the meeting notes",
    "click at the blue button",
    "open a new terminal tab",
    "make the background darker",
    "scroll up to the top",
    "type the search query",
    "open the image gallery",
    "pause the current task",
    "show the help dialog",
    "play the requested song",
    "show the calendar view",
    "type a short reply",
    "open the downloads folder",
    "show the music library",
    "open the video player",
    "type the shopping list",
    "pause the current video",
    "show the battery status",
    "open the photo gallery",
    "click the next button",
    "scroll to the bottom",
    "open the calendar app",
    "play the morning news podcast",
    "type the meeting notes",
    "show the storage usage",
    "open the email drafts",
    "pause the downloaded video",
    "click the save button",
    "scroll back to the top",
    "open the weather radar",
    "play the focus playlist",
    "type the grocery order",
    "show the network status",
    "open the reminder list",
    "pause the lecture recording",
    "click the download button",
    "scroll through the article",
    "open the recipe collection",
    "play the workout playlist",
    "type the travel itinerary",
    "show the calendar month",
    "open the bookmark folder",
    "pause the podcast episode",
    "click the refresh icon",
    "scroll up to the header",
    "open the shopping cart",
    "play the coding tutorial",
    "type the packing checklist",
    "show the sunrise schedule",
    "open the favorites folder",
    "pause the audiobook chapter",
    "click the subscribe button",
    "scroll down to the footer",
    "open the fitness tracker",
    "play the language lesson",
    "type the journal entry",
    "show the moon phases",
    "open the recipe book",
    "pause the guided meditation",
    "click the print button",
    "scroll sideways through photos",
    "open the astronomy club",
    "play the history lecture",
    "type the birthday message",
    "show the tide schedule",
    "open the recipe organizer",
    "pause the nature documentary",
    "click the archive folder",
    "scroll through the catalog",
    "open the chess club board",
    "play the jazz recordings",
    "type the book club notes",
    "show the pollen forecast",
    "open the photo albums",
    "pause the radio broadcast",
    "click the checkout button",
    "scroll through the gallery",
    "open the astronomy pictures",
    "play the blues recordings",
    "type the packing notes",
    "show the rainfall forecast",
    "open the bookmarked chapters",
    "pause the violin performance",
    "click the wishlist items",
    "scroll through the timeline",
    "open the astronomy society",
    "play the chamber recordings",
    "type the grievance letter",
    "show the barometric forecast",
    "open the bookmarked lectures",
    "pause the orchestral recording",
    "click the checkout basket",
    "scroll through the itinerary",
    "open the astronomy society pages",
    "play the chamber quartets",
    "type the condolence letter",
    "show the frost forecast",
    "open the bookmarked essays",
    "pause the symphony recording",
    "click the wishlist hearts",
    "scroll through the photo timeline",
]


def _nb_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_$()/.-]+", (text or "").lower())


def _nb_features(text: str) -> list[str]:
    """Word tokens (weighted x2) plus character trigrams of the
    normalized text — trigrams let unseen word variants (e.g.
    'backups' vs 'backup') inherit signal from seed phrases."""
    words = _nb_tokens(text)
    norm = " " + " ".join(words) + " "
    grams = [norm[i:i + 3] for i in range(len(norm) - 2)] if len(norm) >= 3 else []
    bigrams = [f"{a} {b}" for a, b in zip(words, words[1:])]
    grams4 = [norm[i:i + 4] for i in range(len(norm) - 3)] if len(norm) >= 4 else []
    grams5 = [norm[i:i + 5] for i in range(len(norm) - 4)] if len(norm) >= 5 else []
    grams6 = [norm[i:i + 6] for i in range(len(norm) - 5)] if len(norm) >= 6 else []
    grams7 = [norm[i:i + 7] for i in range(len(norm) - 6)] if len(norm) >= 7 else []
    grams8 = [norm[i:i + 8] for i in range(len(norm) - 7)] if len(norm) >= 8 else []
    grams9 = [norm[i:i + 9] for i in range(len(norm) - 8)] if len(norm) >= 9 else []
    grams10 = [norm[i:i + 10] for i in range(len(norm) - 9)] if len(norm) >= 10 else []
    grams11 = [norm[i:i + 11] for i in range(len(norm) - 10)] if len(norm) >= 11 else []
    grams12 = [norm[i:i + 12] for i in range(len(norm) - 11)] if len(norm) >= 12 else []
    grams13 = [norm[i:i + 13] for i in range(len(norm) - 12)] if len(norm) >= 13 else []
    grams14 = [norm[i:i + 14] for i in range(len(norm) - 13)] if len(norm) >= 14 else []
    grams15 = [norm[i:i + 15] for i in range(len(norm) - 14)] if len(norm) >= 15 else []
    return words * 2 + grams + bigrams + grams4 + grams5 + grams6 + grams7 + grams8 + grams9 + grams10 + grams11 + grams12 + grams13 + grams14 + grams15


def _build_nb():
    vocab: set[str] = set()
    counts: dict[str, dict[str, int]] = {"risky": {}, "safe": {}}
    totals = {"risky": 0, "safe": 0}
    for label, corpus in (("risky", _NB_RISKY), ("safe", _NB_SAFE)):
        for phrase in corpus:
            for tok in _nb_features(phrase):
                vocab.add(tok)
                counts[label][tok] = counts[label].get(tok, 0) + 1
                totals[label] += 1
    return vocab, counts, totals


_NB_VOCAB, _NB_COUNTS, _NB_TOTALS = _build_nb()

_BLOCK_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"sudo\s+(rm|dd|mkfs|shutdown|poweroff|halt)",
        r"mkfs\.", r"dd\s+if=", r"shutdown\b", r"poweroff\b", r"halt\b",
        r"curl[^|]*\|\s*(?:sh|bash)\b", r"wget[^|]*\|\s*(?:sh|bash)\b",
        r":\(\)\s*\{",                    # fork bomb shape
        r">\s*/dev/sd[a-z]", r"chmod\s+777\s+/",
        r"(api[_-]?key|password|passwd|secret|token)\s*[:=]\s*\S+",
        r"BEGIN (RSA|OPENSSH|PRIVATE) KEY",
    )
]


@dataclass
class Decision:
    verdict: str  # "ok" | "risky" | "blocked"
    reason: str = ""


@dataclass(frozen=True)
class ConfirmationRequest:
    """Structured risky-action confirmation prompt.

    ``confirm_id`` is an unguessable correlation id; ``action`` is the
    human-readable action description, ``kind`` the action kind, ``reason``
    why the safety guard flagged it, and ``source`` the requesting surface.
    """
    confirm_id: str
    action: str
    kind: str = ""
    reason: str = ""
    source: str = ""
    timeout_s: float | None = None
    summary: str = ""

    @property
    def description(self) -> str:
        return self.action


@dataclass(frozen=True)
class ConfirmationDecision:
    """Structured result of a confirmation prompt (truthy when approved)."""
    approved: bool
    reason: str = ""
    source: str = ""
    timed_out: bool = False
    confirm_id: str = ""

    def __bool__(self) -> bool:
        return bool(self.approved)


class ActionBlocked(Exception):
    def __init__(self, action: Action, reason: str):
        super().__init__(f"blocked {action.describe()}: {reason}")
        self.action, self.reason = action, reason


_REQUEST_PARAM_NAMES = frozenset({
    "request", "req", "confirm_request", "confirmation_request",
    "confirmation", "confirm",
})
_DECISION_PARAM_NAMES = frozenset({
    "decision", "safety_decision", "check_decision",
})


def _new_confirmation_id() -> str:
    return f"confirm-{secrets.token_urlsafe(18)}"


def _annotation_is(annotation, cls) -> bool:
    if annotation is cls:
        return True
    if isinstance(annotation, str):
        return bool(re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(cls.__name__)}(?![A-Za-z0-9_])",
            annotation))
    return getattr(annotation, "__name__", None) == cls.__name__


def _is_request_param(param: inspect.Parameter) -> bool:
    return (_annotation_is(param.annotation, ConfirmationRequest)
            or (param.name or "").lower() in _REQUEST_PARAM_NAMES)


def _is_decision_param(param: inspect.Parameter) -> bool:
    return (_annotation_is(param.annotation, Decision)
            or (param.name or "").lower() in _DECISION_PARAM_NAMES)


def _invoke_confirmer(confirmer, action: Action,
                      request: ConfirmationRequest,
                      decision: Decision):
    """Call a legacy or structured confirmer without breaking old shapes.

    Supported callables:
    - ``confirmer(action)`` (legacy, returns bool or ConfirmationDecision)
    - ``confirmer(action, decision)`` (legacy two-arg check-decision form)
    - ``confirmer(request)`` (structured; detected by annotation/parameter
      name, receives ConfirmationRequest)
    """
    try:
        sig = inspect.signature(confirmer)
    except (TypeError, ValueError):
        return confirmer(action)
    positional = []
    var_positional = False
    keyword_only = {}
    for param in sig.parameters.values():
        if param.kind in (param.POSITIONAL_ONLY,
                          param.POSITIONAL_OR_KEYWORD):
            positional.append(param)
        elif param.kind is param.VAR_POSITIONAL:
            var_positional = True
        elif param.kind is param.KEYWORD_ONLY:
            keyword_only[param.name] = param

    if not positional and not var_positional and keyword_only:
        kwargs = {}
        for name, param in keyword_only.items():
            if _is_request_param(param):
                kwargs[name] = request
            elif _is_decision_param(param):
                kwargs[name] = decision
            elif (name or "").lower() == "action":
                kwargs[name] = action
        if kwargs:
            return confirmer(**kwargs)
        return confirmer()

    if len(positional) >= 2:
        first = request if _is_request_param(positional[0]) else action
        second = (request if _is_request_param(positional[1])
                  else decision)
        return confirmer(first, second)
    if len(positional) == 1:
        first = request if _is_request_param(positional[0]) else action
        return confirmer(first)
    if var_positional:
        return confirmer(action)
    return confirmer()


def _coerce_confirmation_decision(result, request: ConfirmationRequest
                                  ) -> ConfirmationDecision:
    if isinstance(result, ConfirmationDecision):
        timed_out = bool(result.timed_out)
        approved = bool(result.approved) and not timed_out
        reason = result.reason
        if timed_out and not reason:
            reason = "approval timed out"
        if not approved and not reason:
            reason = "confirmation denied"
        return ConfirmationDecision(
            approved=approved,
            reason=reason,
            source=result.source or "confirmer",
            timed_out=timed_out,
            confirm_id=result.confirm_id or request.confirm_id,
        )
    approved = bool(result)
    return ConfirmationDecision(
        approved=approved,
        reason="" if approved else "confirmation denied",
        source="confirmer",
        timed_out=False,
        confirm_id=request.confirm_id,
    )


TYPED_LINE_CAP = 4000
TYPED_LINE_NOTE = " (the whole typed line)"
_LINE_BREAKS = frozenset("\r\n\u2028\u2029")


@dataclass
class TypedLine:
    """Text typed since the last Return (Freefall parity).

    A command typed in pieces (`type "su"`, `type "do rm -rf /"`, Return)
    passes each piece's check; the Return checks the whole accumulated line
    against the deny and heuristic rules.  One record per guard/session.
    """
    text: str = ""
    overflow: bool = False


def _action_key_tokens(action: Action) -> list[str]:
    return [t.lower() for t in (
        _key_tokens(action.args.get("keys"))
        + _key_tokens(action.args.get("key")))]


def _is_return_action(action: Action) -> bool:
    if action.kind != "key":
        return False
    tokens = _action_key_tokens(action)
    if any(t in ("return", "enter") for t in tokens):
        return True
    if ("control" in tokens or "ctrl" in tokens) and (
            "m" in tokens or "j" in tokens):
        return True
    return False


def _lone_edit_key(action: Action) -> str | None:
    if action.kind != "key":
        return None
    tokens = _action_key_tokens(action)
    if len(tokens) != 1:
        return None
    if tokens[0] in ("backspace", "back_space", "delete", "del"):
        return tokens[0]
    return None


def _after_last_line_break(text: str) -> tuple[str, bool]:
    """Return (remaining line after last unescaped line break, had_break)."""
    last = -1
    for i, ch in enumerate(text):
        if ch in _LINE_BREAKS and not (i > 0 and text[i - 1] == "\\"):
            last = i
    if last >= 0:
        return text[last + 1:], True
    return text, False


class SafetyGuard:
    def __init__(self,
                 confirmer: Callable[..., bool] | None = None):
        # confirmer None => deny risky actions (safe non-interactive default)
        self.confirmer = confirmer
        self.typed_line = TypedLine()

    @staticmethod
    def _haystack(action: Action) -> str:
        return " ".join(str(v) for v in action.args.values())

    def _text_decision(self, text: str, *, note: str = "") -> Decision | None:
        """Apply the deny/heuristic typed-text rules to one candidate line."""
        if not text:
            return None
        synthetic = Action("type", {"text": text})
        blocked = _blocked_reason(synthetic, text)
        if blocked is not None:
            return Decision("blocked", blocked + note if note else blocked)
        readings = _deny_readings(text)
        if any(_SHELL_VERB_RE.search(t) for t in readings):
            return Decision(
                "risky",
                "typed text looks like a shell command; needs review" + note)
        if any(_CMDSUB_RE.search(t) for t in readings):
            return Decision(
                "risky",
                "typed text contains command substitution; needs review" + note)
        if any(_CREDENTIAL_WORD_RE.search(t) for t in readings):
            return Decision(
                "risky", "typed text mentions credentials; needs review" + note)
        if any(_URL_RE.search(t) and _TRANSFER_RE.search(t) for t in readings):
            return Decision(
                "risky",
                "typed text transfers data to a URL/IP; needs review" + note)
        return None

    def _classify(self, action: Action) -> Decision:
        hay = self._haystack(action)
        blocked = _blocked_reason(action, hay)
        if blocked is not None:
            return Decision("blocked", blocked)
        if action.kind in RISKY_KINDS:
            return Decision("risky", f"{action.kind} is irreversible and needs review")
        if _is_close_quit_combo(action):
            return Decision(
                "risky", "close/quit window shortcut needs confirmation")
        if action.kind in ("type", "key"):
            # Whole-line check: Return checks the line typed since the last
            # Return; a typed line break also presses Return mid-text.
            check_line = None
            if action.kind == "key" and _is_return_action(action):
                check_line = self.typed_line.text
            elif action.kind == "type":
                text = str(action.args.get("text", "") or "")
                if any(ch in _LINE_BREAKS for ch in text):
                    # Text typed before a line break presses Return mid-text:
                    # check the completed line (previous typed text + prefix).
                    head = []
                    for ch in text:
                        if ch in _LINE_BREAKS:
                            break
                        head.append(ch)
                    check_line = self.typed_line.text + "".join(head)
            if self.typed_line.overflow and check_line:
                return Decision(
                    "risky", "typed line exceeded the safety cap; needs review"
                    + TYPED_LINE_NOTE)
            if check_line:
                line_dec = self._text_decision(
                    check_line, note=TYPED_LINE_NOTE)
                if line_dec is not None:
                    return line_dec
            readings = _deny_readings(hay)
            if any(_SHELL_VERB_RE.search(text) for text in readings):
                return Decision(
                    "risky", "typed text looks like a shell command; needs review")
            if any(_CMDSUB_RE.search(text) for text in readings):
                return Decision(
                    "risky",
                    "typed text contains command substitution; needs review")
            if any(_CREDENTIAL_WORD_RE.search(text) for text in readings):
                return Decision(
                    "risky", "typed text mentions credentials; needs review")
            if any(_URL_RE.search(text) and _TRANSFER_RE.search(text)
                   for text in readings):
                return Decision(
                    "risky", "typed text transfers data to a URL/IP; needs review")
        if _is_modified_delete(action):
            return Decision("risky", "modified delete key needs review")
        return Decision("ok")

    def _update_typed_line(self, action: Action) -> None:
        """Track typed text only after the action is allowed/confirmed."""
        if action.kind == "type":
            text = str(action.args.get("text", "") or "")
            combined = self.typed_line.text + text
            rest, had_break = _after_last_line_break(combined)
            self.typed_line.text = rest
            if had_break:
                self.typed_line.overflow = False
            if len(self.typed_line.text) > TYPED_LINE_CAP:
                self.typed_line.text = self.typed_line.text[-TYPED_LINE_CAP:]
                self.typed_line.overflow = True
        elif action.kind == "key":
            if _is_return_action(action):
                self.typed_line.text = ""
                self.typed_line.overflow = False
            elif _lone_edit_key(action) is not None:
                self.typed_line.text = self.typed_line.text[:-1]

    def check(self, action: Action) -> Decision:
        decision = self._classify(action)
        try:
            _log_guard(
                "check",
                {
                    "verdict": decision.verdict,
                    "reason": decision.reason,
                    "rule": decision.verdict,
                    **_action_log_fields(action),
                },
                level=logging.DEBUG,
            )
        except Exception:
            pass
        return decision

    def ml_risk(self, text: str) -> float:
        """Seed-trained naive-Bayes P(risky) for typed text (0..1).
        Tiny embedded corpus + Laplace smoothing; observability
        signal only — check() verdicts remain rule-based."""
        import math
        toks = _nb_features(text)
        scores = {}
        for label in ("risky", "safe"):
            total = _NB_TOTALS[label] + len(_NB_VOCAB)
            s = math.log(0.5)  # equal priors (equal-size seed corpora)
            for tok in toks:
                s += math.log((_NB_COUNTS[label].get(tok, 0) + 1) / total)
            scores[label] = s
        m = max(scores.values())
        er = math.exp(scores["risky"] - m)
        es = math.exp(scores["safe"] - m)
        probability = er / (er + es)
        try:
            _log_guard(
                "ml_risk",
                {
                    "p_risky": probability,
                    "probability": probability,
                    "chars": len(text) if isinstance(text, str) else 0,
                },
                level=logging.DEBUG,
            )
        except Exception:
            pass
        return probability

    def _score_action(self, action: Action) -> tuple[int, list[str]]:
        hay = self._haystack(action)
        reasons: list[str] = []
        value = 0
        blocked = _blocked_reason(action, hay)
        if blocked is not None:
            return 100, [blocked]
        if action.kind in RISKY_KINDS:
            value = max(value, 70)
            reasons.append(f"risky kind {action.kind}")
        if _is_close_quit_combo(action):
            value = max(value, 60)
            reasons.append("close/quit window shortcut")
        if action.kind in ("type", "key"):
            readings = _deny_readings(hay)
            if any(_SHELL_VERB_RE.search(text) for text in readings):
                value = max(value, 50)
                reasons.append("shell-verb typing")
            cred = any(_CREDENTIAL_WORD_RE.search(text) for text in readings)
            if cred:
                value = max(value, 40)
                reasons.append("credential mention")
            if any(_CMDSUB_RE.search(text) for text in readings):
                value = max(value, 60)
                reasons.append("command substitution")
            if any(_URL_RE.search(text) and _TRANSFER_RE.search(text)
                   for text in readings):
                if any(_IP_RE.search(text) for text in readings):
                    value = max(value, 70)
                    reasons.append("transfer to IP literal")
                else:
                    value = max(value, 40)
                    reasons.append("URL transfer")
                if cred:
                    value = max(value, 70)
                    reasons.append("credential + transfer")
        if _is_modified_delete(action):
            value = max(value, 60)
            reasons.append("modified delete key")
        return value, reasons

    def score(self, action: Action) -> tuple[int, list[str]]:
        """Deterministic risk score 0-100 with reasons (observability;
        authorize() remains the enforcement path and mirrors these
        categories: blocked patterns=100, risky kinds=70, modified
        delete=60, shell-verb typing=50, credential/transfer=40)."""
        value, reasons = self._score_action(action)
        try:
            _log_guard(
                "score",
                {
                    "score": value,
                    "reasons": reasons,
                    **_action_log_fields(action),
                },
                level=logging.DEBUG,
            )
        except Exception:
            pass
        return value, reasons

    def _confirmation_request(self, action: Action,
                              decision: Decision) -> ConfirmationRequest:
        return ConfirmationRequest(
            confirm_id=_new_confirmation_id(),
            action=action.describe(),
            kind=str(getattr(action, "kind", "") or ""),
            reason=decision.reason or "risky action needs confirmation",
            source="safety",
        )

    def _confirm_action(self, action: Action, decision: Decision,
                        request: ConfirmationRequest
                        ) -> ConfirmationDecision:
        if self.confirmer is None:
            return ConfirmationDecision(
                approved=False,
                reason="no confirmer configured (default deny)",
                source="default-deny",
                timed_out=False,
                confirm_id=request.confirm_id,
            )
        try:
            result = _invoke_confirmer(
                self.confirmer, action, request, decision)
        except KeyboardInterrupt:
            return ConfirmationDecision(
                approved=False,
                reason="confirmation interrupted",
                source="confirmer",
                timed_out=False,
                confirm_id=request.confirm_id,
            )
        except Exception as exc:
            detail = _logging_utils.redact(str(exc))[:_SECURITY_LOG_LIMIT]
            _log_guard(
                "confirmation_error",
                {
                    "error": f"{type(exc).__name__}: {detail}",
                    "confirm_id": request.confirm_id,
                    "kind": request.kind,
                    "source": "confirmer",
                    "timeout_s": request.timeout_s,
                },
                level=logging.WARNING,
            )
            _warn(f"confirmation failed: {type(exc).__name__}: {detail}")
            return ConfirmationDecision(
                approved=False,
                reason=f"confirmation failed: {type(exc).__name__}",
                source="confirmer",
                timed_out=False,
                confirm_id=request.confirm_id,
            )
        return _coerce_confirmation_decision(result, request)

    def authorize(self, action: Action) -> None:
        """Raise ActionBlocked, return None, or raise PermissionError if denied."""
        decision = self._classify(action)
        risk, reasons = self._score_action(action)
        base = _action_log_fields(action)
        if decision.verdict == "blocked":
            try:
                _log_guard(
                    "authorize",
                    {
                        **base,
                        "result": "blocked",
                        "verdict": "blocked",
                        "rule": "blocked_pattern",
                        "risk": risk,
                        "reasons": reasons,
                        "reason": decision.reason,
                    },
                    level=logging.INFO,
                )
            except Exception:
                pass
            raise ActionBlocked(action, decision.reason)
        if decision.verdict == "risky":
            request = self._confirmation_request(action, decision)
            try:
                _log_guard(
                    "confirmation_request",
                    {
                        "confirm_id": request.confirm_id,
                        "action": base["action"],
                        "kind": request.kind or base["kind"],
                        "reason": request.reason,
                        "source": request.source,
                        "timeout_s": request.timeout_s,
                    },
                    level=logging.INFO,
                )
            except Exception:
                pass
            confirmation = self._confirm_action(action, decision, request)
            approved = bool(confirmation.approved) and not confirmation.timed_out
            try:
                _log_guard(
                    "confirmation_decision",
                    {
                        "confirm_id": confirmation.confirm_id or request.confirm_id,
                        "action": base["action"],
                        "kind": request.kind or base["kind"],
                        "reason": confirmation.reason,
                        "source": confirmation.source,
                        "timeout_s": request.timeout_s,
                        "approved": approved,
                        "timed_out": confirmation.timed_out,
                    },
                    level=logging.INFO,
                )
            except Exception:
                pass
            if not approved:
                try:
                    _log_guard(
                        "authorize",
                        {
                            **base,
                            "result": "denied",
                            "verdict": "risky",
                            "rule": "confirmation_denied",
                            "risk": risk,
                            "reasons": reasons,
                            "reason": decision.reason,
                            "confirmation_reason": confirmation.reason,
                            "confirm_id": confirmation.confirm_id or request.confirm_id,
                            "confirmation_id": confirmation.confirm_id or request.confirm_id,
                            "source": confirmation.source,
                            "timed_out": confirmation.timed_out,
                            "approved": False,
                        },
                        level=logging.INFO,
                    )
                except Exception:
                    pass
                parts = [decision.reason]
                conf_reason = confirmation.reason or "confirmation denied"
                if conf_reason and conf_reason != decision.reason:
                    parts.append(conf_reason)
                if confirmation.timed_out and "timed out" not in \
                        " ".join(parts).lower():
                    parts.append("timed out")
                if confirmation.source:
                    parts.append(f"source={confirmation.source}")
                detail = "; ".join(p for p in parts if p)
                raise PermissionError(
                    f"risky action not confirmed: {action.describe()} "
                    f"({detail})")
            self._update_typed_line(action)
            try:
                _log_guard(
                    "authorize",
                    {
                        **base,
                        "result": "allow",
                        "verdict": "risky",
                        "rule": "confirmation_approved",
                        "risk": risk,
                        "reasons": reasons,
                        "reason": decision.reason,
                        "confirm_id": confirmation.confirm_id or request.confirm_id,
                        "confirmation_id": confirmation.confirm_id or request.confirm_id,
                        "source": confirmation.source,
                        "timed_out": confirmation.timed_out,
                        "approved": True,
                    },
                    level=logging.INFO,
                )
            except Exception:
                pass
            return
        self._update_typed_line(action)
        try:
            _log_guard(
                "authorize",
                {
                    **base,
                    "result": "allow",
                    "verdict": "ok",
                    "rule": "ok",
                    "risk": risk,
                    "reasons": reasons,
                    "reason": decision.reason,
                },
                level=logging.INFO,
            )
        except Exception:
            pass


def interactive_confirmer(input_fn=input) -> Callable[..., ConfirmationDecision]:
    def confirm(request=None) -> ConfirmationDecision:
        if isinstance(request, ConfirmationRequest):
            confirm_id = request.confirm_id
            action_text = request.action
            reason = request.reason
        else:
            confirm_id = ""
            action = request
            action_text = (action.describe()
                           if hasattr(action, "describe") else str(action))
            reason = ""
        prompt = f"OpenSkydive wants to run a risky action:\n  {action_text}\n"
        if reason:
            prompt += f"Reason: {reason}\n"
        prompt += "Allow it? [y/N] "
        try:
            answer = input_fn(prompt)
        except EOFError:
            _warn("confirmation input closed (EOF)")
            return ConfirmationDecision(
                approved=False,
                reason="confirmation input closed (EOF)",
                source="interactive",
                confirm_id=confirm_id,
            )
        except OSError:
            _warn("confirmation input unavailable")
            return ConfirmationDecision(
                approved=False,
                reason="confirmation input unavailable",
                source="interactive",
                confirm_id=confirm_id,
            )
        except KeyboardInterrupt:
            _warn("confirmation interrupted")
            return ConfirmationDecision(
                approved=False,
                reason="confirmation interrupted",
                source="interactive",
                confirm_id=confirm_id,
            )
        except Exception as exc:
            _warn(f"confirmation input failed: {type(exc).__name__}: {exc}")
            return ConfirmationDecision(
                approved=False,
                reason="confirmation input failed",
                source="interactive",
                confirm_id=confirm_id,
            )
        approved = (isinstance(answer, str)
                    and answer.strip().lower() in ("y", "yes"))
        return ConfirmationDecision(
            approved=approved,
            reason="approved by user" if approved else "denied by user",
            source="interactive",
            timed_out=False,
            confirm_id=confirm_id,
        )
    return confirm


def denying_confirmer(request=None) -> ConfirmationDecision:
    confirm_id = (request.confirm_id
                  if isinstance(request, ConfirmationRequest) else "")
    return ConfirmationDecision(
        approved=False,
        reason="denied by default",
        source="default-deny",
        timed_out=False,
        confirm_id=confirm_id,
    )


def allowing_confirmer(request=None) -> ConfirmationDecision:
    """Only wired up by the explicit --auto-confirm-risky CLI flag."""
    confirm_id = (request.confirm_id
                  if isinstance(request, ConfirmationRequest) else "")
    return ConfirmationDecision(
        approved=True,
        reason="auto-confirmed",
        source="auto-confirm",
        timed_out=False,
        confirm_id=confirm_id,
    )
