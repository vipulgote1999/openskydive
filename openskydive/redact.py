"""Scrub credentials from text before it is shown or logged.

Provider errors sometimes echo request details back: an API key in a query
parameter, an ``Authorization`` header, URL credentials, or a token-shaped
string.  :func:`redact` replaces configured secret values and common credential
shapes with :data:`MARK`, while leaving ordinary error text, status codes and
coordinates readable.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import os
import re

MARK = "[redacted]"
SECURE_WINDOW = "[secure window]"

# Provider-related env vars that commonly hold credentials.  All of them also
# match one of the secret suffixes below, but listing them is explicit and
# documents the expected names.
DEFAULT_ENV_NAMES = (
    "OPENAI_API_KEY",
    "OPENCODE_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENSKYDIVE_DEXTER_KEY",
)
_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_KEY")
_MIN_SECRET_LEN = 8  # shorter values are ordinary words, not keys
MAX_SCAN = 64 * 1024  # only inspect this much text; errors are cut short anyway

_remembered_envs: set[str] = set()

# Conservative whole-word matches for window titles that commonly belong to
# password prompts / authentication / credential dialogs.  Word boundaries
# keep ordinary words such as "passenger", "secretary" or "logging" safe.
_SENSITIVE_TITLE_RE = re.compile(
    r"(?<![a-z0-9])"
    r"(?:"
    r"pass[ -]*(?:word|code|phrase)s?"
    r"|passwd"
    r"|sign[ -]+in"
    r"|signin"
    r"|log[ -]+in"
    r"|login"
    r"|logon"
    r"|authenticat(?:e|ion|ing)"
    r"|credentials?"
    r"|secrets?"
    r")"
    r"(?![a-z0-9])",
    re.I,
)

# A URL token runs to whitespace.  URLs are handled with linear string ops
# below instead of a backtracking regex such as ``://\S*@``.
_NONSPACE = re.compile(r"\S+")

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Authorization: Bearer <token> / Basic <token> (and quoted JSON variants).
    (
        re.compile(
            r"\b(Authorization[\"']?\s*[:=]\s*[\"']?(?:Bearer|Basic)\s+)"
            r"[^\s\"',;&}]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Query parameters that commonly carry keys or signed-URL credentials:
    # ?key=, &api_key=, &access_token=, &token=, &secret=, &sig=, &signature=,
    # including AWS/Google signed URL params.
    (
        re.compile(
            r"([?&](?:key|api[_-]?key|apikey|access[_-]?token|token|secret"
            r"|sig|signature|x-amz-signature|x-goog-signature"
            r"|x-amz-credential|x-amz-security-token)=)"
            r"[^&\s\"'<>]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # OpenAI/Anthropic/OpenRouter style keys: sk-..., sk-ant-..., sk-or-v1-...
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), MARK),
    # Slack tokens: xoxb-, xoxp-, xoxa-, xoxo-, xoxr-, xoxs-
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{8,}"), MARK),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z_-]{8,}"), MARK),
    # Vercel AI Gateway keys
    (re.compile(r"\bvck_[A-Za-z0-9_-]{8,}"), MARK),
    # GitHub personal access tokens and fine-grained PATs
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}"), MARK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), MARK),
    # JWTs: three base64url segments, the first starting with {"alg" (eyJ...)
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"
        ),
        MARK,
    ),
    # AWS access key IDs (AKIA..., ASIA..., etc.).
    (re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AIPA|ANPA|ANVA|ASCA)"
                r"[A-Z0-9]{16}\b"), MARK),
    # Cookie / Set-Cookie header values (also JSON-quoted keys).  Values
    # shorter than six characters are ordinary words, not credentials.
    (
        re.compile(
            r"\b((?:set[_-]?)?cookie[\"']?\s*[:=]\s*)"
            r"([\"']?)"
            r"(?=\S[^\r\n\"']{5,})"
            r"(?!(?:Bearer|Basic)\b)"
            r"[^\r\n\"']+",
            re.I,
        ),
        r"\1\2" + MARK,
    ),
    # Generic key/value assignments outside URLs: api_key=..., x-api-key: ...,
    # password=..., client_secret=..., private_key=..., auth_token=...,
    # session_token=..., AWS access/secret key labels, etc.  A label plus
    # separator is required and the value must be at least 6 characters so
    # prose such as "password is too short" stays intact.
    (
        re.compile(
            r"\b((?:x-api-key|x-goog-api-key|x-auth-token|x-access-token"
            r"|api[_-]?key|apikey"
            r"|private[_-]?key|secret[_-]?key"
            r"|(?:aws[_-]?)?secret[_-]?access[_-]?key"
            r"|aws[_-]?access[_-]?key(?:[_-]?id)?"
            r"|access[_-]?key(?:[_-]?id)?"
            r"|access[_-]?token|refresh[_-]?token|auth[_-]?token"
            r"|session[_-]?token|private[_-]?token"
            r"|client[_-]?secret"
            r"|password|passwd)[\"']?\s*[:=]\s*[\"']?)"
            r"(?!(?:Bearer|Basic)\b)"
            r"(?=[^\s\"';,&}]{6,})"
            r"[^\s\"';,&}]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
]

# Multi-line PEM private-key blocks (RSA, EC, OPENSSH, ENCRYPTED, PGP, ...).
_PEM_BEGIN_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*?PRIVATE KEY(?: BLOCK)?-----",
    re.I,
)
_PEM_END_RE = re.compile(
    r"-----END [A-Z0-9 ]*?PRIVATE KEY(?: BLOCK)?-----",
    re.I,
)


def _scrub_pem(text: str) -> str:
    """Scrub PEM/OpenSSH/PGP private-key blocks in a single linear pass.

    Both complete ``BEGIN ... END`` blocks and an unterminated trailing key
    tail (for example a truncated provider error body) are replaced with
    :data:`MARK`.  Public keys and certificates are left untouched.
    """
    upper = text.upper()
    if "-----BEGIN " not in upper or "PRIVATE KEY" not in upper:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        begin = _PEM_BEGIN_RE.search(text, pos)
        if begin is None:
            out.append(text[pos:])
            break
        out.append(text[pos:begin.start()])
        end = _PEM_END_RE.search(text, begin.end())
        out.append(MARK)
        if end is None:
            pos = n
        else:
            pos = end.end()
    return "".join(out)


def remember_env(name: str) -> None:
    """Treat environment variable *name* as holding a secret from now on."""
    if isinstance(name, str) and name:
        _remembered_envs.add(name)


def _secret_env_names() -> set[str]:
    names = set(DEFAULT_ENV_NAMES) | set(_remembered_envs)
    names.update(
        name for name in os.environ if name.upper().endswith(_SECRET_SUFFIXES)
    )
    return names


def configured_secrets() -> list[str]:
    """Values of configured/secret-looking env vars, longest first."""
    values = {
        value
        for name in _secret_env_names()
        if len(value := os.environ.get(name, "")) >= _MIN_SECRET_LEN
    }
    return sorted(values, key=lambda value: (-len(value), value))


def _scrub_url_token(token: str) -> str:
    """Redact ``user:pass@`` authority credentials in every URL in *token*."""
    if "://" not in token:
        return token
    parts: list[str] = []
    i = 0
    n = len(token)
    while i < n:
        scheme_end = token.find("://", i)
        if scheme_end < 0:
            parts.append(token[i:])
            break
        auth_start = scheme_end + 3
        auth_end = auth_start
        while auth_end < n and token[auth_end] not in "/?#":
            auth_end += 1
        at = token.rfind("@", auth_start, auth_end)
        if at < 0:
            parts.append(token[i:auth_end])
            i = auth_end
            continue
        parts.append(token[i:auth_start])
        parts.append(MARK)
        parts.append(token[at:auth_end])  # keep "@host..."
        i = auth_end
    return "".join(parts)


def _scrub_urls(text: str) -> str:
    if "://" not in text:
        return text
    return _NONSPACE.sub(lambda m: _scrub_url_token(m.group(0)), text)


def redact(text: str, extra: Iterable[str] = ()) -> str:
    """Return *text* with secrets and credential-shaped tokens redacted.

    Non-string or empty input is returned unchanged.  Only the first
    :data:`MAX_SCAN` characters are inspected, keeping the cost bounded for
    huge provider bodies.  Configured env secret values and *extra* values
    (each at least 8 characters) are replaced longest-first so an overlap
    cannot leave part of a longer secret visible.
    """
    if not isinstance(text, str) or not text:
        return text
    text = text[:MAX_SCAN]

    extra_values = (
        (extra,) if isinstance(extra, str) else (extra or ())
    )
    candidates = {
        value
        for value in (*configured_secrets(), *extra_values)
        if isinstance(value, str) and len(value) >= _MIN_SECRET_LEN
    }
    for value in sorted(candidates, key=lambda value: (-len(value), value)):
        if value in text:
            text = text.replace(value, MARK)

    text = _scrub_urls(text)
    text = _scrub_pem(text)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def is_sensitive_window_title(title: str) -> bool:
    """Conservatively detect window titles likely showing a secure prompt.

    Matches whole words/phrases such as password, passcode, passphrase,
    sign in / sign-in, log in / login, authentication, credential and secret.
    Ordinary words that merely contain those substrings ("passenger",
    "secretary", "logging") are not matched.
    """
    if not isinstance(title, str) or not title.strip():
        return False
    return bool(_SENSITIVE_TITLE_RE.search(title))


def _redact_window_value(value, extra: Iterable[str] = ()):
    if isinstance(value, str):
        if is_sensitive_window_title(value):
            return SECURE_WINDOW
        return redact(value, extra=extra)
    if isinstance(value, Mapping):
        return {_redact_window_value(k, extra): _redact_window_value(v, extra)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_window_value(item, extra) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_window_value(item, extra) for item in value)
    if isinstance(value, set):
        return {_redact_window_value(item, extra) for item in value}
    return redact(value, extra=extra) if isinstance(value, str) else value


def redact_window_context(titles_or_mapping_or_str, extra: Iterable[str] = ()):
    """Redact secrets in window-title context and mask secure window titles.

    Accepts a single title/string, a mapping of window metadata/titles, or a
    list/tuple of titles.  Strings are first scrubbed with :func:`redact`;
    sensitive titles (password prompts, sign-in/login dialogs, credential or
    secret windows) are replaced with :data:`SECURE_WINDOW`.

    Note: OpenSkydive reads pixels, not an AT-SPI accessibility tree, so it
    cannot inspect individual password fields' ``secure`` role the way
    Freefall does.  Masking sensitive window titles is the analogous
    client-side privacy guard for password/authentication surfaces.
    """
    return _redact_window_value(titles_or_mapping_or_str, extra)
