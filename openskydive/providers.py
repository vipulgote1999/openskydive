"""Planner providers: turn (instruction, latest frame) into Actions.

Providers never execute anything and never retain :class:`Frame` references
across calls.  ``plan_stream`` passes its frame sequence explicitly to a
single call's internal path (no shared cross-call frame buffer), and any
transient encoded payloads live only in local variables for that call.
The only cross-call state is bounded, content-keyed encoded-image byte
caches (for latency) and, for the legacy Dexter command bridge only, the
previous encoded PNG used for change detection.  All of it is cleared by
``clear_caches()`` and ``close()`` on every provider and wrapper, and a
provider closed while a call is in flight discards/refuses later writes.

Backends and wrappers in this module:

- ``MockProvider`` — deterministic, offline, no key (default/demo/CI).
- ``OpenAICompatibleProvider`` — any OpenAI-compatible chat endpoint the
  user configures with *their own* key (env ``OPENAI_API_KEY`` etc.).
- ``DexterProvider`` — optional Steelman Labs Dexter-1 0.8B VLA server
  speaking binary ``vla_protocol`` (default ``ws://127.0.0.1:8765/ws``)
  or an injectable/legacy command bridge; ActionsMessage rows are mapped
  to Actions and still pass the safety guard. See ``docs/DEXTER.md``.
- ``RealtimeAudioProvider`` — experimental Realtime-style audio/text
  event adapter over an injectable transport or websocket endpoint.
- ``D1OmniProvider`` — optional LiquidAI d1-Omni-2B quantized GGUF
  served by llama.cpp ``/v1/systemone`` (default
  ``http://127.0.0.1:18080/v1/systemone``): one-pass text+picture
  (+audio) decisions mapped to grid clicks. See ``docs/D1-OMNI.md``.
- ``FallbackProvider`` — ordered provider chain; first success wins and
  failures are collected.
- ``HybridProvider`` — Dexter-first routing with chat-LLM fallback for
  semantic steps or when Dexter fails before progress.
- ``PlannedHybridProvider`` — chat LLM plans the task once; Dexter
  grounds pointer steps live with planned-coordinate fallback.

``resolve_provider`` builds these from CLI/env configuration.
"""
from __future__ import annotations

import base64
import hashlib
import io
from collections import OrderedDict, deque
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, quote_plus, urlparse, urlsplit
import uuid

from . import __version__
from . import logging_utils as _logging_utils
from .actions import Action
from .netpolicy import (
    URLPolicyError,
    validate_local_provider_url,
    validate_realtime_ws_url,
)
from .redact import redact
from .frames import Frame, encode_png, frame_png


def _downscaled_png(frame: Frame, max_width: int):
    """PNG bytes for `frame`, downscaled (nearest, integer step) to
    at most `max_width` px when raw pixels are available. Returns
    (png_bytes, scale) where scale = original_width / sent_width —
    returned coordinates must be multiplied by it. Encoded-only
    frames pass through at scale 1.0. Downscaling cuts live-model
    latency (measured: full-HD x8 frames were seconds-scale)."""
    if (not frame.pixels or not frame.width or not max_width
            or frame.width <= max_width):
        return frame_png(frame), 1.0
    step = -(-frame.width // max_width)  # ceil
    if step <= 1:
        return frame_png(frame), 1.0
    w, h, px = frame.width, frame.height, frame.pixels
    new_w = -(-w // step)
    out = bytearray(new_w * 3 * (-(-h // step)))
    oy = 0
    for sy in range(0, h, step):
        row = px[sy * w * 3:(sy + 1) * w * 3]
        orow = oy * new_w * 3
        out[orow:orow + new_w * 3:3] = row[0::3][::step]
        out[orow + 1:orow + new_w * 3:3] = row[1::3][::step]
        out[orow + 2:orow + new_w * 3:3] = row[2::3][::step]
        oy += 1
    return encode_png(new_w, oy, bytes(out)), w / new_w


def _frame_content_digest(frame: Frame, *extra) -> bytes:
    """Deterministic content-based cache key for a frame.

    Hashes the actual pixels or encoded bytes plus frame dimensions (and
    any extra cache parameters such as max width / view geometry) so two
    frames that reuse seq/timestamp/dimensions but differ in content never
    collide.  Never retains a reference to the Frame object."""
    h = hashlib.blake2b(digest_size=16)
    encoded = frame.encoded
    # When a frame carries its encoded image, hash those bytes instead of
    # re-hashing the multi-megabyte raw RGB buffer (same captured content).
    blobs = ((b"encoded", encoded),) if encoded is not None else (
        (b"pixels", frame.pixels),)
    for tag, blob in blobs:
        if blob is None:
            h.update(b"-")
        else:
            h.update(b"+")
            h.update(tag)
            h.update(len(blob).to_bytes(8, "big"))
            h.update(blob)
    h.update(b"|dims:")
    h.update(int(frame.width or 0).to_bytes(8, "big", signed=True))
    h.update(int(frame.height or 0).to_bytes(8, "big", signed=True))
    for part in extra:
        encoded = str(part).encode("utf-8", "surrogatepass")
        h.update(b"|")
        h.update(len(encoded).to_bytes(8, "big"))
        h.update(encoded)
    return h.digest()


def _scale_actions(actions, factor: float):
    """Scale action coordinates from sent-image space back to the
    original frame space (no-op at factor 1)."""
    if factor == 1.0:
        return actions
    for a in actions:
        for key in ("x", "y", "x1", "y1", "radius"):
            if key in a.args:
                try:
                    a.args[key] = int(round(a.args[key] * factor))
                except Exception:
                    pass
    return actions


class ProviderError(RuntimeError):
    """Provider failure with optional routing/retry metadata.

    ``provider`` names the backend that failed, ``status`` carries an HTTP
    status when applicable, and ``retryable`` tells wrappers such as
    :class:`FallbackProvider` whether another backend may be tried.  The
    constructor stays compatible with plain ``ProviderError("msg")`` use and
    preserves ``.args``.
    """

    def __init__(self, message="", *args, provider=None, status=None,
                 retryable=False):
        super().__init__(message, *args)
        self.provider = provider
        self.status = status
        self.retryable = bool(retryable)


_LINE_BREAK_RE = re.compile(r"[\r\n\v\f\x85\u2028\u2029]+")

# Chat-template / role markers and markdown syntax that untrusted desktop
# context (window titles, action history) must never be able to inject into
# the planner prompt as instructions or conversation turns.
_CHAT_TEMPLATE_TOKEN_RE = re.compile(r"<\|[^<>|]{0,64}\|>")
_CHAT_ROLE_PREFIX_RE = re.compile(
    r"<\|im_start\|>\s*(?:system|assistant|user|developer|tool)\b",
    re.IGNORECASE)
_ROLE_TAG_RE = re.compile(
    r"</?(?:system|assistant|user|developer|tool|notes?|context|"
    r"instructions?|prompt|human|ai|message|messages|im_start|im_end|"
    r"start_of_turn|end_of_turn|scratchpad|thinking|system_prompt|"
    r"function_call|observation|observations|input|output)\b[^<>]*>",
    re.IGNORECASE)
_MD_FENCE_LINE_RE = re.compile(
    r"(?m)^[ \t]*(?:`{3,}|~{3,})[^\r\n]*$")
_MD_FENCE_RE = re.compile(r"(?:`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|#{1,6}[ \t]*$)")
_MD_RULE_RE = re.compile(r"(?m)^[ \t]*(?:[-*_][ \t]*){3,}$")
_CONTEXT_WS_RE = re.compile(
    r"[\s\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_MARKER_ONLY_RE = re.compile(r"[#>*_~`|\-\s]+")


def _sanitize_context_text(text, limit: int = 300) -> str:
    """Flatten untrusted context into one plain, marker-free line.

    Window titles and history entries are data, never planner instructions.
    Collapse CR/LF and control whitespace, remove chat-template/role tags,
    markdown fences, heading/rule markers, drop marker-only values, and cap
    the result to ``limit`` characters.  Ordinary action text is unchanged.
    """
    if text is None:
        return ""
    try:
        value = str(text)
    except Exception:
        return ""
    value = _CHAT_ROLE_PREFIX_RE.sub(" ", value)
    value = _CHAT_TEMPLATE_TOKEN_RE.sub(" ", value)
    value = _ROLE_TAG_RE.sub(" ", value)
    value = _MD_FENCE_LINE_RE.sub(" ", value)
    value = _MD_FENCE_RE.sub(" ", value)
    value = _MD_RULE_RE.sub(" ", value)
    value = _MD_HEADING_RE.sub(" ", value)
    value = _CONTEXT_WS_RE.sub(" ", value).strip()
    if not value or _MARKER_ONLY_RE.fullmatch(value):
        return ""
    if limit is not None:
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 300
        if cap >= 0:
            value = value[:cap].rstrip()
    return value


def _redact_error(value, extra=()) -> str:
    """Redact credentials and flatten line/control breaks in error text.

    Provider/server/transport errors are embedded in single-line
    ``ProviderError`` messages; raw newlines could forge extra status lines.
    """
    text = redact(str(value), extra=extra) if value is not None else ""
    return _LINE_BREAK_RE.sub(" ", text)


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _remember_secret(value) -> None:
    """Remember a non-trivial credential so logging scrubs it everywhere."""
    try:
        if isinstance(value, str) and len(value) >= 8:
            _logging_utils.remember_secret(value)
    except Exception:
        pass


def _remember_url_secrets(url) -> None:
    try:
        parsed = urlsplit(str(url))
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            low = str(key).lower()
            if any(tok in low for tok in ("token", "key", "secret",
                                          "password", "sig")):
                _remember_secret(value)
    except Exception:
        pass


def _safe_log_endpoint(url, *secrets) -> str:
    """Return a log-safe endpoint string without credentials/query tokens."""
    try:
        text = str(url)
    except Exception:
        return "<unprintable>"
    try:
        text = re.sub(r"(?i)(://)[^/@?#]*@", r"\1[redacted]@", text)
        if "?" in text:
            text = text.split("?", 1)[0] + "?[redacted]"
        if "#" in text:
            text = text.split("#", 1)[0] + "#[redacted]"
        extras = tuple(
            secret for secret in secrets
            if isinstance(secret, str) and len(secret) >= 8
        )
        return _logging_utils.redact(text, extras)
    except Exception:
        try:
            return _logging_utils.redact(str(url))
        except Exception:
            return "[redacted]"


def _log_provider_event(event: str, data=None, *,
                        level: int = logging.DEBUG,
                        component: str = "provider") -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "provider", event, data or {}, level=level, component=component)
    except Exception:
        pass


def _actions_log(actions) -> list[dict]:
    out = []
    for action in list(actions or []):
        try:
            out.append({
                "kind": action.kind,
                "args": dict(action.args),
                "source": getattr(action, "source", ""),
            })
        except Exception:
            out.append({"kind": str(action)})
    return out


def _frame_meta(frame) -> dict:
    return {
        "seq": getattr(frame, "seq", None),
        "width": getattr(frame, "width", None),
        "height": getattr(frame, "height", None),
        "source": getattr(frame, "source", None),
    }


def _strip_media_fields(obj):
    """Replace raw base64 audio/image/frame strings with metadata only."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            low = str(key).lower()
            media_key = (
                low in ("audio", "frame", "jpeg", "image", "png")
                or "b64" in low or "base64" in low
                or "jpeg" in low or "png" in low
            )
            if media_key and isinstance(value, str):
                out[key] = {
                    "omitted": True,
                    "chars": len(value),
                    "sha256": hashlib.sha256(
                        value.encode("utf-8", "replace")).hexdigest(),
                }
            else:
                out[key] = _strip_media_fields(value)
        return out
    if isinstance(obj, (list, tuple)):
        return [_strip_media_fields(item) for item in obj]
    return obj


def _validate_dexter_endpoint(url: str) -> None:
    """Reject non-loopback / credential-bearing Dexter websocket URLs.

    Dexter is a local backend: only ``ws://`` loopback endpoints without
    userinfo are accepted (never ``wss://`` or remote hosts).  The raised
    ProviderError carries only a fixed policy reason, never the raw URL.
    """
    try:
        validate_local_provider_url(url, allowed_schemes=("ws",))
    except URLPolicyError as exc:
        raise ProviderError(
            f"dexter server endpoint rejected: {_redact_error(exc)}"
        ) from exc


def _centre(frame: Frame) -> tuple[int, int]:
    return (max(0, frame.width // 2), max(0, frame.height // 2)) if frame.width else (640, 400)


# Mock planner instruction parsing.  Word lists keep a single captured app
# name from swallowing the rest of a multi-clause task sentence (live bug:
# "open Chrome navigate to YouTube then search ..." became one gtk-launch
# app name).  Generic browser names are canonicalised to Chrome because
# backends map Chrome and "browser" is not a launchable desktop id.
_MOCK_APP_MAX_CHARS = 60
_MOCK_APP_MAX_WORDS = 4
_MOCK_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]*$")
_MOCK_APP_STOP_WORDS = frozenset({
    "and", "then", "navigate", "go", "search", "play", "watch", "find",
    "look", "type", "write", "say", "click", "press", "open", "in", "on",
    "to", "into", "at", "for", "with", "using", "from", "by", "via",
    "activate", "focus", "circle", "highlight", "annotate", "wait",
})
_GENERIC_BROWSER_APPS = frozenset({
    "browser", "web browser", "internet browser", "default browser",
})
_BROWSER_APP_NAMES = frozenset({
    "chrome", "google chrome", "google-chrome", "chromium",
    "chromium browser", "firefox", "mozilla firefox", "brave",
    "brave browser", "microsoft edge", "edge", "opera", "vivaldi",
}) | _GENERIC_BROWSER_APPS
_SITE_URLS = {
    "youtube": "https://www.youtube.com/",
    "google": "https://www.google.com/",
    "github": "https://github.com/",
    "gmail": "https://mail.google.com/",
    "wikipedia": "https://www.wikipedia.org/",
}
_MOCK_EXPLICIT_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
_MOCK_DOMAIN_RE = re.compile(
    r"(?<![@\w.-])(?:www\.)?"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}"
    r"(?::\d{1,5})?(?:/[^\s<>\"']*)?", re.I)
_MOCK_QUOTED_SEARCH_RE = re.compile(
    r"\b(?:search|look\s+up)\s+(?:for\s+)?(['\"`])(.+?)\1", re.I)
_MOCK_QUOTED_PLAY_RE = re.compile(
    r"\b(?:play|watch)\s+(['\"`])(.+?)\1", re.I)
_MOCK_SEARCH_QUERY_RE = re.compile(
    r"\b(?:search|look\s+up)\s+(?:for\s+)?(.+?)"
    r"(?=(?:\s+(?:and(?:\s+then)?|then)\b"
    r"|\s+(?:play|watch|click|open|type|navigate|press|find)\b"
    r"|[,;!?\n\r]|\.(?=\s|$)|$))", re.I)
_MOCK_PLAY_QUERY_RE = re.compile(
    r"\b(?:play|watch)\s+(.+?)"
    r"(?=(?:\s+(?:and(?:\s+then)?|then)\b"
    r"|\s+(?:search|click|open|type|navigate|press|find)\b"
    r"|[,;!?\n\r]|\.(?=\s|$)|$))", re.I)


def _parse_mock_open_app(text: str) -> str | None:
    """Extract a short app name after ``open``, stopping at punctuation,
    conjunctions/task verbs and clause prepositions.  Returns None rather
    than emit an overly long or sentence-like app argument."""
    m = re.search(r"\bopen\b", text, re.I)
    if not m:
        return None
    tail = text[m.end():].lstrip()
    if not tail:
        return None
    tail = re.split(r"[,;.!?\n\r]+", tail, maxsplit=1)[0].strip()
    if not tail:
        return None
    while True:
        new = re.sub(r"^(?:the|a|an|up)\s+", "", tail, flags=re.I)
        if new == tail:
            break
        tail = new.strip()
    words: list[str] = []
    for token in re.finditer(r"\S+", tail):
        cleaned = token.group(0).strip("\"'`“”‘’()[]{}")
        if not cleaned:
            continue
        low_tok = cleaned.lower().strip("\"'`“”‘’.,:;!?")
        if not low_tok:
            continue
        if low_tok in _MOCK_APP_STOP_WORDS:
            break
        if low_tok == "browser" and words:
            # Allow "web/internet/default browser"; stop "Chrome browser"
            # at the trailing generic noun.
            if " ".join(words).lower() not in {
                    "web", "internet", "default"}:
                break
        words.append(cleaned)
        if len(words) > 12:
            break
    while words and words[-1].lower() in {"app", "application", "program"}:
        words.pop()
    app = re.sub(r"\s+", " ", " ".join(words)).strip(" .")
    if (not app or len(app) > _MOCK_APP_MAX_CHARS
            or len(app.split()) > _MOCK_APP_MAX_WORDS):
        return None
    if not _MOCK_APP_RE.fullmatch(app):
        return None
    if app.lower() in _MOCK_APP_STOP_WORDS:
        return None
    return app


def _clean_mock_query(raw: str, kind: str) -> str | None:
    q = re.sub(r"\s+", " ", str(raw).strip())
    q = q.strip("\"'`“”‘’")
    q = re.sub(r"^please\s+", "", q, flags=re.I)
    if kind == "play":
        for _ in range(2):
            new = re.sub(
                r"^(?:the|a|an|its|this|that|my|our|some)\s+", "", q,
                flags=re.I)
            if new == q:
                break
            q = new
    q = re.sub(
        r"\s+(?:on|in|at)\s+(?:youtube|google|the\s+web|the\s+browser)\s*$",
        "", q, flags=re.I)
    for _ in range(2):
        new = re.sub(r"\s+(?:videos?|clips?|movies?|songs?)\s*$", "", q,
                     flags=re.I)
        if new == q:
            break
        q = new
    q = q.strip(" \t\"'`“”‘’.,;:!?-")
    return q[:200].rstrip() or None


def _extract_mock_browser_query(text: str) -> tuple[str | None, str]:
    """Return (query, kind) from a search/play clause; kind is 'search',
    'play' or '' when nothing usable was found."""
    # Quoted queries preserve the complete phrase verbatim, including
    # words that look like clause verbs ("open source whiteboard" was
    # previously truncated to "Excalidraw" at "open" in real50).
    m = _MOCK_QUOTED_SEARCH_RE.search(text)
    if m:
        q = _clean_mock_query(m.group(2), "search")
        if q:
            return q, "search"
    m = _MOCK_QUOTED_PLAY_RE.search(text)
    if m:
        q = _clean_mock_query(m.group(2), "play")
        if q:
            return q, "play"
    m = _MOCK_SEARCH_QUERY_RE.search(text)
    if m:
        q = _clean_mock_query(m.group(1), "search")
        if q:
            return q, "search"
    m = _MOCK_PLAY_QUERY_RE.search(text)
    if m:
        q = _clean_mock_query(m.group(1), "play")
        if q:
            return q, "play"
    return None, ""


def _normalize_mock_url(raw: str) -> str | None:
    raw = raw.strip().strip("\"'<>").rstrip(".,;:!?)]}'\"")
    if not raw:
        return None
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return raw


def _extract_mock_browser_url(text: str) -> str | None:
    m = _MOCK_EXPLICIT_URL_RE.search(text)
    if m:
        url = _normalize_mock_url(m.group(0))
        if url:
            return url
    m = _MOCK_DOMAIN_RE.search(text)
    if m:
        return _normalize_mock_url(m.group(0))
    return None


def _mock_search_url(query: str, youtube: bool) -> str:
    encoded = quote_plus(query)
    if youtube:
        return ("https://www.youtube.com/results?search_query=" + encoded)
    return "https://www.google.com/search?q=" + encoded

_YT_VIDEO_ID_RE = re.compile(r'"videoId":"([A-Za-z0-9_-]{11})"')
_YT_FETCH_CACHE: "OrderedDict[str, str | None]" = OrderedDict()


def _fetch_youtube_first_video_id(query: str, timeout: float = 2.5) -> str | None:
    """Best-effort lookup of the first YouTube result's videoId for a query.

    Returns None on any network/HTTP/parse failure so callers fall back to the
    search-results URL. Bounded read, injectable for tests (no network in CI).
    """
    key = (query or "").strip().lower()
    if not key:
        return None
    if key in _YT_FETCH_CACHE:
        _YT_FETCH_CACHE.move_to_end(key)
        return _YT_FETCH_CACHE[key]
    vid = None
    try:
        url = ("https://www.youtube.com/results?search_query="
               + quote_plus(query))
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/126.0 Safari/537.36"),
            "Accept-Language": "en-US,en;q=0.9",
            "Cookie": "CONSENT=YES+",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2_097_152)
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8", "ignore")
        text = str(raw)
        # Prefer the first organic search-result videoRenderer block: raw
        # first "videoId" occurrences can be a playlist/radio shelf (live
        # bug: opened an unrelated playlist video instead of result #1).
        m = re.search(r'"videoRenderer":\s*\{"videoId":"([A-Za-z0-9_-]{11})"',
                      text)
        if m is None:
            m = _YT_VIDEO_ID_RE.search(text)
        if m:
            vid = m.group(1)
    except Exception:
        vid = None
    _YT_FETCH_CACHE[key] = vid
    while len(_YT_FETCH_CACHE) > 32:
        _YT_FETCH_CACHE.popitem(last=False)
    return vid


def _is_youtube_instruction(lower: str) -> bool:
    return bool(re.search(r"\byoutube\b|\byoutu\.be\b", lower or ""))


def _wants_play(lower: str, kind: str) -> bool:
    if kind == "play":
        return True
    return bool(re.search(r"\b(play|watch)\b", lower or ""))


def _fast_mail_actions(text: str) -> list[Action] | None:
    """Deterministic Gmail compose plan for clear draft instructions.

    Gmail compose focuses the To field when opened; Tab moves to Subject and
    Tab again to the message body (live-tested).  This avoids imprecise
    vision coordinate clicks for dialog fields; PlannedHybrid still grounds
    the Compose click with Dexter when available.
    """
    raw = str(text or "")
    low = raw.lower()
    if not re.search(r"\b(gmail|email|e-mail|mail)\b", low):
        return None
    if not re.search(r"\b(draft|compose|write)\b", low):
        return None
    if re.search(r"\bdo\s+not\s+send\b|\bdon't\s+send\b", low) is None \
            and re.search(r"\bsend\b", low):
        # Sending is not implemented by this safe compose-only fast path.
        if re.search(r"\bsend\s+(it|the\s+(mail|email|message))\b", low):
            return None
    subject = None
    body = None
    for m in re.finditer(
            r"\btype\s+([\"']?)(?P<val>.+?)\1\s+into\s+the\s+"
            r"(?P<what>subject|(?:empty\s+)?(?:message\s+)?body)\b",
            raw, re.I):
        val = m.group("val").strip()
        what = m.group("what").lower()
        if what == "subject" and subject is None:
            subject = val
        elif "body" in what and body is None:
            body = val
    if subject is None:
        m = re.search(
            r"\bsubject\s*(?:is|:|of)?\s*[\"']([^\"']{1,120})[\"']",
            raw, re.I)
        if m:
            subject = m.group(1).strip()
    if body is None:
        m = re.search(
            r"\bbody\s*(?:is|:|of)?\s*[\"']([^\"']{1,1000})[\"']",
            raw, re.I)
        if m:
            body = m.group(1).strip()
    if subject is None and body is None:
        m = re.search(
            r"\bsubject\s+(?:is\s+)?(?P<subj>.+?)\s+(?:and|with)\s+"
            r"body\s+(?:is\s+)?(?P<body>.+?)(?=\.\s+(?:Do not|Don't|"
            r"Confirm|Send)\b|[.!?]?\s*$)", raw, re.I | re.S)
        if m:
            subject = m.group("subj").strip().strip('"\'')
            body = m.group("body").strip().strip('"\'')
    if not subject and not body:
        return None
    # Open Gmail with the compose dialog directly (no fragile Compose click);
    # Gmail focuses the To field when compose=new opens.
    acts: list[Action] = [
        Action("open_url",
               {"url": "https://mail.google.com/mail/u/0/#inbox?compose=new"},
               "fast-path"),
        Action("wait", {"seconds": 5}, "fast-path"),
    ]
    recipient = None
    m = re.search(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", raw)
    if m:
        recipient = m.group(0).rstrip(".,;:")
    else:
        m = re.search(
            r"\b(?:mail|email|message)\s+to\s+"
            r"([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,3})",
            raw, re.I)
        if m:
            rec = m.group(1).strip().rstrip(".,;:")
            rec = re.split(r"\s+(?:with|and|about|subject|body)\b", rec,
                           maxsplit=1, flags=re.I)[0].strip()
            recipient = rec or None
    if recipient:
        acts.extend([
            Action("type", {"text": recipient}, "fast-path"),
            Action("key", {"keys": ["Return"]}, "fast-path"),
            Action("wait", {"seconds": 1}, "fast-path"),
        ])
    if subject is not None:
        acts.append(Action("key", {"keys": ["Tab"]}, "fast-path"))
        acts.append(Action("type", {"text": subject}, "fast-path"))
    if body is not None:
        acts.append(Action("key", {"keys": ["Tab"]}, "fast-path"))
        acts.append(Action("type", {"text": body}, "fast-path"))
    acts.append(Action("wait", {"seconds": 1}, "fast-path"))
    return acts


def _fast_editor_actions(text: str) -> list[Action] | None:
    """Deterministic xed/gedit new-document save flow.

    Live-tested keyboard path: the GTK Save As dialog opens with
    Ctrl+Shift+S (plain Ctrl+S is a no-op for unsaved xed docs), Alt+N
    focuses the Name field, Ctrl+A selects the old name, typing an
    absolute path and Return saves the file.  Ctrl+N starts a clean
    untitled document (xed may restore stale session tabs on launch).
    """
    raw = str(text or "")
    low = raw.lower()
    if not re.search(r"\b(xed|gedit|text\s+editor)\b", low):
        return None
    if not re.search(r"\b(save|saving)\b", low):
        return None
    path = None
    m = re.search(r"(?<![\w/])/(?:[\w.\-]+/)*[\w.\-]+\.[A-Za-z0-9]{1,8}\b",
                  raw)
    if m:
        path = m.group(0).rstrip(".,;:")
    if not path:
        return None
    content = None
    for pat in (
            r"\btype\s+(?:the\s+text\s+)?([\"'])(?P<val>.+?)\1\s+into\s+the\s+"
            r"(?:document|editor|file)",
            r"\btype\s+(?:the\s+text\s+)?(?P<val>.+?)\s+into\s+the\s+"
            r"(?:document|editor|file)",
            r"\b(?:with\s+)?(?:the\s+)?(?:text|content)\s+([\"'])(?P<val2>.+?)\1"):
        m = re.search(pat, raw, re.I)
        if m:
            content = (m.groupdict().get("val")
                       or m.groupdict().get("val2") or "").strip()
            break
    if content is None:
        for pat in (
                r"\btype\s+(?:the\s+text\s+|text\s+)?([\"'])(?P<val3>.+?)\1",
                r"\btype\s+(?:the\s+text\s+|text\s+)?(?P<val4>.+?)\s+"
                r"(?=(?:,?\s*(?:and\s+)?save\b))"):
            m = re.search(pat, raw, re.I)
            if m:
                content = (m.groupdict().get("val3")
                           or m.groupdict().get("val4") or "").strip()
                break
    if content is None:
        return None
    # Strip trailing clause punctuation that may be attached to unquoted text.
    content = re.sub(r"\s*[.,;]\s*$", "", content).strip()
    if not content:
        return None
    app = "gedit" if re.search(r"\bgedit\b", low) else "xed"
    return [
        Action("open_app", {"app": app}, "fast-path"),
        Action("wait", {"seconds": 0.4}, "fast-path"),
        Action("key", {"keys": ["ctrl", "n"]}, "fast-path"),
        Action("wait", {"seconds": 0.25}, "fast-path"),
        # The embedded OpenSkydive xed side panel can hold keyboard focus
        # when the editor launches; click the document area first.
        Action("click", {"x": 900, "y": 450,
                         "target": "empty document body in text editor"},
               "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("type", {"text": content}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["ctrl", "shift", "s"]}, "fast-path"),
        Action("wait", {"seconds": 1.5,
                        "until_window_title": "Save"}, "fast-path"),
        Action("key", {"keys": ["alt", "n"]}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["ctrl", "a"]}, "fast-path"),
        Action("type", {"text": path}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 2.0,
                        "until_file_exists": path,
                        "until_file_min_bytes": 1}, "fast-path"),
    ]


def _safe_calc_value(expr: str) -> float | None:
    """Evaluate a simple arithmetic expression safely (no eval)."""
    import ast as _ast
    import operator as _op
    ops = {_ast.Add: _op.add, _ast.Sub: _op.sub,
           _ast.Mult: _op.mul, _ast.Div: _op.truediv,
           _ast.Pow: _op.pow, _ast.Mod: _op.mod,
           _ast.USub: _op.neg, _ast.UAdd: _op.pos}
    try:
        node = _ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def ev(n):
        if isinstance(n, _ast.Expression):
            return ev(n.body)
        if isinstance(n, _ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, _ast.BinOp) and type(n.op) in ops:
            return ops[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, _ast.UnaryOp) and type(n.op) in ops:
            return ops[type(n.op)](ev(n.operand))
        raise ValueError("unsupported expression")

    try:
        out = ev(node)
        if out != out or abs(out) > 1e15:
            return None
        return out
    except Exception:
        return None


def _fast_libreoffice_impress_actions(text: str) -> list[Action] | None:
    """Deterministic LibreOffice Impress title + ODP save flow.

    Real59: planner clicked the template dialog/title wrong and left no file.
    Verified keyboard path (real60): open Impress, Escape template dialog,
    click title placeholder (960,300), type content, Ctrl+Shift+S, Alt+N
    Name field, Ctrl+A, absolute .odp path, Return.
    """
    raw = str(text or "")
    low = raw.lower()
    if "libreoffice impress" not in low:
        return None
    if not re.search(r"\b(?:save|saving)\b", low):
        return None
    pm = re.search(
        r"(?<![\w/])(/(?:[\w.\-]+/)*[\w.\-]+\.odp)\b", raw, re.I)
    if not pm:
        return None
    path = pm.group(1)
    content = None
    for pat in (
            r"""\btype\s+(?:the\s+text\s+)?(["'])(?P<v>.+?)\1\s+into\s+"""
            r"""the\s+(?:slide\s+)?title\s+(?:placeholder|box)""",
            r"""\btype\s+(?:the\s+text\s+)?(["'])(?P<v>.+?)\1""",
            r"""\bslide\s+title\s+(?:with\s+)?(["'])(?P<v>.+?)\1"""):
        m = re.search(pat, raw, re.I)
        if m:
            content = m.group("v").strip()
            break
    if not content:
        return None
    content = re.sub(r"\s*[.,;]\s*$", "", content).strip()
    if not content:
        return None
    return [
        Action("open_app", {"app": "LibreOffice Impress"}, "fast-path"),
        Action("wait", {"seconds": 0.35}, "fast-path"),
        Action("click", {"x": 960, "y": 300,
                         "target": "slide title placeholder"}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("type", {"text": content}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["ctrl", "shift", "s"]}, "fast-path"),
        Action("wait", {"seconds": 1.5,
                        "until_window_title": "Save"}, "fast-path"),
        Action("key", {"keys": ["alt", "n"]}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["ctrl", "a"]}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("type", {"text": path}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 2.0,
                        "until_file_exists": path,
                        "until_file_min_bytes": 1}, "fast-path"),
    ]


def _fast_libreoffice_writer_actions(text: str) -> list[Action] | None:
    """Deterministic LibreOffice Writer new-document save (.odt).

    Live real55/real56: LLM Save As clicks missed the Name field/Save button
    and left a blank unsaved doc.  Verified keyboard path: wait for Writer,
    click body, type content, Ctrl+Shift+S, Alt+N Name field, Ctrl+A path,
    Return saves an ODT with the exact text.
    """
    raw = str(text or "")
    low = raw.lower()
    if "libreoffice writer" not in low:
        return None
    if not re.search(r"\b(?:save|saving)\b", low):
        return None
    pm = re.search(
        r"(?<![\w/])(/(?:[\w.\-]+/)*[\w.\-]+\.odt)\b", raw, re.I)
    if not pm:
        return None
    path = pm.group(1)
    content = None
    for pat in (
            r"""\btype\s+(?:the\s+text\s+)?(["'])(?P<v>.+?)\1\s+into\s+"""
            r"""the\s+(?:new\s+)?(?:document|writer(?:\s+document)?)""",
            r"""\btype\s+(?:the\s+text\s+)?(["'])(?P<v>.+?)\1""",
            r"""\b(?:document|new\s+document)\s+with\s+(?:the\s+text\s+)?"""
            r"""(["'])(?P<v>.+?)\1"""):
        m = re.search(pat, raw, re.I)
        if m:
            content = m.group("v").strip()
            break
    if not content:
        return None
    content = re.sub(r"\s*[.,;]\s*$", "", content).strip()
    if not content:
        return None
    return [
        Action("open_app", {"app": "LibreOffice Writer"}, "fast-path"),
        # open_app already waited for an active window; only a short paint
        # settle is needed before clicking the document body.
        Action("wait", {"seconds": 0.35}, "fast-path"),
        Action("click", {"x": 960, "y": 540,
                         "target": "empty Writer document body"}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("type", {"text": content}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["ctrl", "shift", "s"]}, "fast-path"),
        Action("wait", {"seconds": 1.5,
                        "until_window_title": "Save"}, "fast-path"),
        Action("key", {"keys": ["alt", "n"]}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["ctrl", "a"]}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("type", {"text": path}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 2.0,
                        "until_file_exists": path,
                        "until_file_min_bytes": 1}, "fast-path"),
    ]


def _fast_libreoffice_calc_actions(text: str) -> list[Action] | None:
    """Deterministic LibreOffice Calc A1 formula entry.

    Uses --norestore launch, Ctrl+Home to force A1, types the formula and
    confirms with Return. Avoids LLM coordinate clicks that land on the wrong
    cell (live real39: formula landed in C12 while A1 was requested).
    """
    raw = str(text or "")
    low = raw.lower()
    if "libreoffice" not in low or "calc" not in low:
        return None
    cell = re.search(r"\bcell\s+([A-Z]{1,2})(\d{1,4})\b", raw, re.I)
    if cell and (cell.group(1).upper() != "A" or cell.group(2) != "1"):
        return None
    tail = (r"(?=\s+in\s+(?:cell\s+)?[A-Z]{1,2}\d{1,4}\b"
            r"|[,.]|\band\b|\bconfirm|\bshow|\bresult|$)")
    expr = None
    for pat in (
            r"\b(?:compute|calculate|evaluate)\s+"
            r"(?:the\s+formula\s+)?=?(?P<expr>[0-9\s+\-*/().×÷xX^]+?)" + tail,
            r"\benter\s+(?:the\s+)?formula\s+=?(?P<expr>[0-9\s+\-*/().×÷xX^]+?)"
            + tail,
            r"\benter\s+=?(?P<expr>[0-9][0-9\s+\-*/().×÷xX^]+?)" + tail):
        m = re.search(pat, raw, re.I)
        if m:
            expr = m.group("expr").strip()
            break
    if not expr:
        return None
    expr = (expr.replace("×", "*").replace("÷", "/").replace("^", "**"))
    expr = re.sub(r"(?<=\d)\s*[xX]\s*(?=\d)", "*", expr)
    expr = re.sub(r"\s+", "", expr)
    if not expr or _safe_calc_value(expr) is None:
        return None
    return [
        Action("open_app", {"app": "LibreOffice Calc"}, "fast-path"),
        Action("wait", {"seconds": 0.35}, "fast-path"),
        Action("key", {"keys": ["ctrl", "home"]}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("type", {"text": "=" + expr}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 0.4}, "fast-path"),
    ]


def _fast_calculator_actions(text: str) -> list[Action] | None:
    """Deterministic GNOME Calculator entry: keyboard expression + Return.

    Vision planners otherwise click calculator buttons with guessed
    coordinates and mis-enter digits (live failure: 123*45 became 456).
    GNOME Calculator accepts keyboard input natively; Escape clears.
    """
    raw = str(text or "")
    low = raw.lower()
    if not re.search(r"\b(calculator|calc)\b", low):
        return None
    # "LibreOffice Calc" / spreadsheet cell tasks belong to the Calc app
    # fast path, not GNOME Calculator.
    if (re.search(r"\b(libreoffice\s+calc|spreadsheet)\b", low)
            or re.search(r"\bcell\s+[A-Z]{1,3}\d{1,4}\b", raw, re.I)):
        return None
    m = re.search(
        r"\b(?:compute|calculate|evaluate|work\s+out)\s+"
        r"(?P<expr>[0-9\s+\-*/().×÷xX^]+?)\s*"
        r"(?=,|\.\s|\band\b|\bconfirm\b|\bshow\b|\bresult\b|$)",
        raw, re.I)
    if not m:
        return None
    expr = m.group("expr").strip()
    expr = (expr.replace("×", "*").replace("÷", "/")
                .replace("^", "**"))
    # Treat 'x' between digits as multiplication.
    expr = re.sub(r"(?<=\d)\s*[xX]\s*(?=\d)", "*", expr)
    expr = re.sub(r"\s+", "", expr)
    if not expr or not re.search(r"\d", expr):
        return None
    if _safe_calc_value(expr) is None:
        return None
    return [
        Action("open_app", {"app": "Calculator"}, "fast-path"),
        Action("wait", {"seconds": 0.3}, "fast-path"),
        Action("key", {"keys": ["Escape"]}, "fast-path"),
        Action("key", {"keys": ["Escape"]}, "fast-path"),
        Action("type", {"text": expr}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 0.3}, "fast-path"),
    ]


def _fast_excalidraw_actions(text: str, *, width: int = 1920,
                             height: int = 1080) -> list[Action] | None:
    """Deterministic Excalidraw block-diagram drawing flow.

    One-shot vision planners mis-target the toolbar/arrow tool and recovery
    re-plans leave arrows/title missing.  Use Excalidraw's keyboard shortcuts
    (t/r/a), explicit x1,y1->x,y drags in canvas gaps, and a title/4-block
    horizontal transformer flow with gaps so arrows are clearly visible.
    Coordinates scale to the provided frame dimensions and stay out of the
    toolbar and left properties panel.
    """
    raw = str(text or "")
    low = raw.lower()
    if not re.search(r"\b(excalidraw|excalib\s*drop)\b", low):
        return None
    if not re.search(r"\b(draw|sketch|create|diagram)\b", low):
        return None
    if not re.search(r"\btransformer\b", low):
        return None
    if not re.search(r"\b(architecture|diagram|model|network)\b", low):
        return None
    W = max(800, int(width or 1920))
    H = max(600, int(height or 1080))
    box_w = max(90, min(255, int(W * 0.13)))
    gap = max(24, min(78, int(W * 0.04)))
    total_w = box_w * 4 + gap * 3
    start_x = max(300, (W - total_w) // 2)
    top = max(340, int(H * 0.39))
    box_h = max(110, min(150, int(H * 0.14)))
    center_y = top + box_h // 2
    title_y = max(285, top - 90)
    blank_x = min(W - 70, start_x + total_w + 60)
    blank_y = min(H - 80, top + box_h + 80)
    labels = ["Input", "Attention", "Feed Forward", "Output"]
    acts: list[Action] = [
        Action("open_url", {"url": "https://excalidraw.com"}, "fast-path"),
        Action("wait", {"seconds": 5.0,
                        "until_window_title": "Excalidraw"}, "fast-path"),
        # Title appears as soon as the document head parses; allow the
        # canvas/React bundle a brief settle before sending shortcuts.
        Action("wait", {"seconds": 0.7}, "fast-path"),
        # Title first, using text tool shortcut t on blank canvas.
        Action("key", {"keys": ["t"]}, "fast-path"),
        Action("click", {"x": start_x + 10, "y": title_y,
                         "target": "blank canvas title position"}, "fast-path"),
        Action("type", {"text": "Transformer Architecture"}, "fast-path"),
        Action("key", {"keys": ["Escape"]}, "fast-path"),
        Action("click", {"x": blank_x, "y": blank_y,
                         "target": "blank canvas to deselect"}, "fast-path"),
    ]
    for i, label in enumerate(labels):
        x1 = start_x + i * (box_w + gap)
        y1 = top
        x2 = x1 + box_w
        y2 = top + box_h
        acts.extend([
            Action("key", {"keys": ["r"]}, "fast-path"),
            Action("drag", {"x1": x1, "y1": y1, "x": x2, "y": y2,
                            "target": f"rectangle for {label} block"},
                   "fast-path"),
            Action("key", {"keys": ["t"]}, "fast-path"),
            Action("click", {"x": x1 + box_w // 2, "y": top + box_h // 3,
                             "target": f"inside {label} rectangle"},
                   "fast-path"),
            Action("type", {"text": label}, "fast-path"),
            Action("key", {"keys": ["Escape"]}, "fast-path"),
            Action("click", {"x": blank_x, "y": blank_y,
                             "target": "blank canvas to deselect"},
                   "fast-path"),
        ])
    for i in range(3):
        left_gap = start_x + i * (box_w + gap) + box_w + 8
        right_gap = start_x + (i + 1) * (box_w + gap) - 8
        acts.extend([
            Action("key", {"keys": ["a"]}, "fast-path"),
            Action("drag", {"x1": left_gap, "y1": center_y,
                            "x": right_gap, "y": center_y,
                            "target": "arrow in gap between blocks"},
                   "fast-path"),
            Action("click", {"x": blank_x, "y": blank_y,
                             "target": "blank canvas to deselect"},
                   "fast-path"),
        ])
    acts.append(Action("wait", {"seconds": 0.3}, "fast-path"))
    return acts


def _fast_evince_actions(text: str) -> list[Action] | None:
    """Deterministic Document Viewer (Evince) PDF open flow.

    Open Evince, wait for its window/focus, Ctrl+O file chooser, Ctrl+L
    location entry, absolute PDF path, Return, wait for rendering. Avoids
    focus races that left a real42 attempt typing into Nemo.
    """
    raw = str(text or "")
    low = raw.lower()
    if not ("evince" in low or "document viewer" in low
            or "pdf viewer" in low):
        return None
    if "pdf" not in low:
        return None
    m = re.search(r"(?<![\w/])(/(?:[\w.\-]+/)*[\w.\-]+\.pdf)\b",
                  raw, re.I)
    if not m:
        return None
    path = m.group(1)
    return [
        Action("open_app", {"app": "Evince"}, "fast-path"),
        Action("wait", {"seconds": 0.25}, "fast-path"),
        Action("key", {"keys": ["ctrl", "o"]}, "fast-path"),
        Action("wait", {"seconds": 1.0,
                        "until_window_title": "Open Document"}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("key", {"keys": ["ctrl", "l"]}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("type", {"text": path}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 1.5,
                        "until_window_title": os.path.basename(path)},
               "fast-path"),
    ]


def _fast_nemo_rename_actions(text: str, *, width: int = 1920,
                               height: int = 1080) -> list[Action] | None:
    """Deterministic Files (Nemo) rename via search results + F2.

    Real45: LLM coordinate clicks missed the file in a full folder grid.
    Flow: launch Nemo, Ctrl+L directory, Ctrl+F old basename, Return to run
    search, click the single result row near the top of the search list,
    F2, replace the name with the new basename (Ctrl+A), Return.
    """
    raw = str(text or "")
    low = raw.lower()
    if not ("nemo" in low or "files (" in low or "files app" in low):
        return None
    if not re.search(r"\brename\b", low):
        return None
    m = re.search(
        r"(?:rename|renaming)\s+[\"'`]?([^\s\"'`,]+?)[\"'`]?\s+"
        r"(?:to|as|into)\s+[\"'`]?([^\s\"'`,]+?)[\"'`]?"
        r"(?=\s*(?:,|\band\b|$))", raw, re.I)
    if not m:
        return None
    old_name, new_name = m.group(1), m.group(2)
    if "/" in old_name or "/" in new_name:
        return None
    d = re.search(r"(?<![\w/])(/(?:[\w.\-]+/)*[\w.\-]+)/?(?=\s|,|\.|$)",
                  raw)
    if not d:
        return None
    directory = d.group(1).rstrip("/") or "/"
    target_path = os.path.join(directory, new_name)
    directory_label = os.path.basename(directory.rstrip("/")) or ""
    nav_wait = {"seconds": 1.0}
    if directory_label:
        nav_wait["until_window_title"] = directory_label
    row_x = max(50, int(width * 0.20))
    row_y = max(80, int(height * 0.222))
    return [
        Action("open_app", {"app": "Files"}, "fast-path"),
        Action("wait", {"seconds": 0.3}, "fast-path"),
        Action("key", {"keys": ["ctrl", "l"]}, "fast-path"),
        Action("wait", {"seconds": 0.12}, "fast-path"),
        Action("type", {"text": directory}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", nav_wait, "fast-path"),
        Action("key", {"keys": ["ctrl", "f"]}, "fast-path"),
        Action("wait", {"seconds": 0.12}, "fast-path"),
        Action("type", {"text": old_name}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 0.5}, "fast-path"),
        Action("click", {"x": row_x, "y": row_y,
                         "target": f"{old_name} search result"}, "fast-path"),
        Action("wait", {"seconds": 0.15}, "fast-path"),
        Action("key", {"keys": ["F2"]}, "fast-path"),
        Action("wait", {"seconds": 0.2}, "fast-path"),
        Action("key", {"keys": ["ctrl", "a"]}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("type", {"text": new_name}, "fast-path"),
        Action("wait", {"seconds": 0.1}, "fast-path"),
        Action("key", {"keys": ["Return"]}, "fast-path"),
        Action("wait", {"seconds": 1.2,
                        "until_file_exists": target_path}, "fast-path"),
    ]


def _fast_browser_actions(text: str, *, video_lookup=None,
                          width: int = 1920,
                          height: int = 1080) -> list[Action] | None:
    """Deterministic direct-URL fast path for obvious web search/play tasks.

    For YouTube play requests, looks up the first videoId (bounded network
    lookup, injectable for tests) and opens the watch URL with autoplay;
    falls back to the direct search-results URL on lookup failure.
    """
    lower = (text or "").lower()
    mail = _fast_mail_actions(text)
    if mail is not None:
        return mail
    editor = _fast_editor_actions(text)
    if editor is not None:
        return editor
    lo_impress = _fast_libreoffice_impress_actions(text)
    if lo_impress is not None:
        return lo_impress
    lo_writer = _fast_libreoffice_writer_actions(text)
    if lo_writer is not None:
        return lo_writer
    lo_calc = _fast_libreoffice_calc_actions(text)
    if lo_calc is not None:
        return lo_calc
    calc = _fast_calculator_actions(text)
    if calc is not None:
        return calc
    excalidraw = _fast_excalidraw_actions(text, width=width, height=height)
    if excalidraw is not None:
        return excalidraw
    evince = _fast_evince_actions(text)
    if evince is not None:
        return evince
    nemo_rename = _fast_nemo_rename_actions(
        text, width=width, height=height)
    if nemo_rename is not None:
        return nemo_rename
    # A simple "open <url>" can skip the planner, but mixed instructions
    # ("open <url>, click Compose, draft a mail") need the full planner —
    # returning only open_url would discard the remaining steps.
    extra_ui_verbs = re.search(
        r"\b(click|type|typing|draft|fill|submit|save|press|write|"
        r"compose|reply|send|delete|paste|select|choose|comment|like|"
        r"scroll|drag|upload|download)\b", lower)
    direct = _extract_mock_browser_url(text)
    if direct and not _MOCK_EXPLICIT_URL_RE.search(text):
        # Bare-domain regex also matches filenames like notes.txt /
        # real41-rename-source.txt. Require explicit web/browser context
        # for schemeless matches and do not treat file-manager/file
        # operations as web URLs.
        web_ctx = bool(re.search(
            r"\b(chrome|chromium|browser|website|webpage|web\s+site|url|"
            r"navigate|online|internet)\b", lower))
        native_ctx = bool(re.search(
            r"\b(files?|nemo|xed|gedit|calculator|calc|writer|libreoffice|"
            r"spreadsheet|rename|move|copy|delete|save|folder|directory)\b",
            lower))
        if (not direct.startswith("www.") and not web_ctx) or (
                native_ctx and not web_ctx):
            direct = None
    query, kind = _extract_mock_browser_query(text)
    if direct and not extra_ui_verbs:
        if query:
            host = (urlparse(direct).hostname or "").lower()
            encoded = quote_plus(query)
            if host in ("github.com", "www.github.com"):
                return [
                    Action("open_url", {
                        "url": f"https://github.com/search?q={encoded}"
                               "&type=repositories"}, "fast-path"),
                    Action("wait", {"seconds": 3}, "fast-path"),
                ]
            if host in ("duckduckgo.com", "www.duckduckgo.com"):
                return [
                    Action("open_url", {
                        "url": f"https://duckduckgo.com/?q={encoded}"},
                        "fast-path"),
                    Action("wait", {"seconds": 3}, "fast-path"),
                ]
            if _is_youtube_instruction(lower) or host in (
                    "youtube.com", "www.youtube.com", "youtu.be"):
                return [
                    Action("open_url", {
                        "url": _mock_search_url(query, True)},
                        "fast-path"),
                    Action("wait", {"seconds": 3}, "fast-path"),
                ]
            # Unknown site with a requested search: defer to the planner
            # rather than dropping the search step by opening the homepage.
            return None
        return [Action("open_url", {"url": direct}, "fast-path")]
    if extra_ui_verbs:
        return None
    if query and _is_youtube_instruction(lower):
        if _wants_play(lower, kind):
            lookup = video_lookup or _fetch_youtube_first_video_id
            try:
                vid = lookup(query)
            except Exception:
                vid = None
            if isinstance(vid, str) and re.match(r"^[A-Za-z0-9_-]{11}$", vid):
                return [Action(
                    "open_url",
                    {"url": f"https://www.youtube.com/watch?v={vid}&autoplay=1"},
                    "fast-path")]
        return [Action("open_url", {"url": _mock_search_url(query, True)},
                       "fast-path")]
    return None


def _history_has_actions(history) -> bool:
    for entry in history or []:
        text = str(entry or "")
        low = text.lower()
        if "verifier rejected" in low or "not verified" in low:
            return True
        if text.startswith("user:"):
            continue
        return True
    return False


def _detect_mock_site(low: str) -> str | None:
    if re.search(r"\byoutube\b|\byoutu\.be\b", low):
        return "youtube"
    for site in _SITE_URLS:
        if re.search(rf"\b{re.escape(site)}\b", low):
            return site
    return None


def _mock_browser_actions(text: str, low: str,
                          app: str) -> list[Action] | None:
    """Deterministic browser-navigation script for common mock commands.

    Opens the browser, focuses the address bar, types a safe http(s) URL
    (a deterministic search-results URL for search/play clauses) and
    presses Return.  Never fabricates click coordinates for a video or
    search result; later grounding is left to a real planner."""
    if app.lower() not in _BROWSER_APP_NAMES:
        return None
    query, query_kind = _extract_mock_browser_query(text)
    site = _detect_mock_site(low)
    url = _extract_mock_browser_url(text)
    if url is not None:
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
        except Exception:
            parsed, host = None, ""
        is_youtube = (host == "youtube.com"
                      or host.endswith(".youtube.com")
                      or host == "youtu.be")
        if (is_youtube and query and parsed is not None
                and parsed.path in ("", "/") and not parsed.query):
            url = _mock_search_url(query, True)
    elif query:
        use_youtube = site == "youtube" or query_kind == "play"
        url = _mock_search_url(query, use_youtube)
    elif site:
        url = _SITE_URLS[site]
    if not url:
        return None
    return [
        Action("open_app", {"app": app}, "mock"),
        Action("key", {"keys": ["ctrl", "l"]}, "mock"),
        Action("type", {"text": url}, "mock"),
        Action("key", {"keys": ["Return"]}, "mock"),
    ]


class MockProvider:
    """Deterministic keyword planner for demos/tests (no vision, no network)."""

    name = "mock"

    def clear_caches(self) -> None:
        """No-op: the mock planner retains no image cache."""

    def close(self) -> None:
        """No-op: the mock planner holds no sockets or caches."""

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Frame-sequence entry point (F1): the mock planner is
        keyword-based and frame-content-independent except for the
        centre point, so it plans from the newest frame."""
        if not frames:
            return []
        return self.plan(instruction, frames[-1], history)

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        call_id = _logging_utils.new_call_id() if active else None
        selected: list[Action] = []
        script: list[Action] = []
        error_for_log = None
        try:
            script = self._script(instruction, frame)
            # History-aware step planner: the session re-asks after every
            # action with a fresh frame; return only the NEXT unexecuted
            # action so the loop is closed (perceive -> act -> perceive).
            from collections import Counter
            done = Counter(history)
            for action in script:
                if done[action.describe()] > 0:
                    done[action.describe()] -= 1
                else:
                    selected = [action]
                    break
            return selected
        except BaseException as exc:
            error_for_log = _redact_error(exc)
            raise
        finally:
            if active:
                try:
                    _logging_utils.log_model_call(
                        "provider.mock",
                        model="mock",
                        backend="mock",
                        endpoint="local:mock",
                        request={
                            "model": "mock",
                            "instruction": instruction,
                            "history": list(history)[-10:],
                            "frame": _frame_meta(frame),
                        },
                        response={
                            "actions": _actions_log(selected),
                            "script_actions": _actions_log(script),
                            "action_count": len(selected),
                        },
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={"mock": True, "demo": True,
                               "script_length": len(script)},
                        call_id=call_id,
                    )
                except Exception:
                    pass

    def _script(self, instruction: str, frame: Frame) -> list[Action]:
        text = instruction.strip()
        low = text.lower()
        cx, cy = _centre(frame)
        acts: list[Action] = []

        m = re.search(r"delete (?:the )?file (\S+)", low)
        if m:
            return [Action("delete_file", {"target": m.group(1)}, self.name)]
        m = re.search(r"send (?:a )?(?:message|email)(?: to \S+)?: (.+)", text, re.I)
        if m:
            return [Action("send_message", {"text": m.group(1)}, self.name)]

        _COLORS = {"black", "white", "red", "green", "blue", "yellow",
                   "purple", "orange", "pink", "cyan", "magenta", "gray", "grey"}
        style: dict = {}
        m = re.search(r"background(?:\s+colou?r)?\s+(?:to\s+)?([a-z]+)", low)
        if m and m.group(1) in _COLORS:
            style["bg"] = m.group(1)
        m = re.search(r"(?:text\s+colou?r|make the text)\s+(?:to\s+)?([a-z]+)", low)
        if m and m.group(1) in _COLORS:
            style["fg"] = m.group(1)
        m = re.search(r"font size (\d+)", low)
        if m:
            style["font_size"] = int(m.group(1))
        elif re.search(r"\b(bigger|larger|enlarge)\b", low):
            style["font_size"] = 18
        elif re.search(r"\b(smaller|reduce)\b", low):
            style["font_size"] = 10
        if style:
            return [Action("overlay_style", style, self.name)]

        m = re.search(r"(?:focus|activate)(?:\s+the)?\s+(.+?)(?:, and | and |$)",
                      text, re.I)
        if m:
            acts.append(Action("activate_window",
                               {"title": m.group(1).strip()}, self.name))

        app = _parse_mock_open_app(text)
        if app:
            if app.lower() in _GENERIC_BROWSER_APPS:
                app = "Chrome"
            browser_acts = _mock_browser_actions(text, low, app)
            if browser_acts is not None:
                return browser_acts
            acts.append(Action("open_app", {"app": app}, self.name))

        m = re.search(r"(?:circle|highlight|annotate).{0,40}?(?:at (\d+)[ ,](\d+)|save button|button)", low)
        if m:
            x = int(m.group(1)) if m.group(1) else cx
            y = int(m.group(2)) if m.group(2) else cy
            acts.append(Action("annotate", {"x": x, "y": y, "radius": 28,
                                            "label": "here"}, self.name))

        m = re.search(r"click(?: at (\d+)[ ,](\d+))?", low)
        if m:
            x = int(m.group(1)) if m.group(1) else cx
            y = int(m.group(2)) if m.group(2) else cy
            acts.append(Action("move", {"x": x, "y": y}, self.name))
            acts.append(Action("click", {"x": x, "y": y}, self.name))

        m = re.search(r"(?:type|write|say) (.+?)(?: and circle|$)", text, re.I)
        if m and not re.search(r"\bclick\b", low.split("type")[0]):
            acts.append(Action("type", {"text": m.group(1).strip() + "\n"}, self.name))

        if not acts:
            acts.append(Action("move", {"x": cx, "y": cy}, self.name))
            acts.append(Action("overlay_text",
                               {"text": f"Working on: {text[:80]}"}, self.name))
        return acts


_NOISY_INSTRUCTION_GUIDANCE = (
    "Interpret the user's instruction by intent, not as flawless text: voice "
    "transcripts and typing may contain speech-to-text mistakes, split or "
    "joined words, missing punctuation, or filler noise. Silently correct "
    "obvious errors in target identifiers before acting — for example "
    "spoken contacts such as 'name at gmail dot com' or 'name at the rate "
    "gmail dot com', and a noisy joined prefix like 'rategmail.com' in an "
    "obvious Gmail context, mean name@gmail.com; obvious provider/domain/"
    "file/URL/app typos should be repaired from context instead of copied "
    "literally. "
    "Never invent a nonsense recipient or domain from filler words. Preserve "
    "the user's requested message/body/label wording unless it is clearly the "
    "same kind of transcription mistake. Only perform fields actually "
    "requested: do not invent extra required fields such as an email Subject "
    "when the user only said 'saying <message>'; leave unspecified optional "
    "fields blank. After typing, inspect the next screenshot to confirm the "
    "value actually landed in the intended field; if a field is empty, "
    "misplaced, or wrong, correct it instead of assuming success or stopping. "
)


_SYSTEM = (
    "You are the planner of a desktop computer-use agent. Reply with ONLY "
    "JSON: {\"actions\":[{\"kind\":..., ...args}]}. Allowed kinds: move, "
    "click, double_click, right_click, drag, scroll, type, key, wait, "
    "open_app, open_url, activate_window, annotate, overlay_text, speak. "
    + _NOISY_INSTRUCTION_GUIDANCE +
    "For native apps (Files/Nemo, Text Editor/xed, Calculator, Settings, "
    "Terminal), use open_app with the plain app name (e.g. open_app "
    "{\"app\": \"Files\"} or \"nemo\", \"Text Editor\", "
    "\"Calculator\") — never click guessed taskbar/dock icon coordinates. "
    "Coordinates are integer pixels "
    "in the SENT image's pixel space (dimensions stated in the "
    "user message; images may be downscaled for transport and the "
    "harness converts your coordinates back to screen pixels). "
    "Ground every coordinate in the newest frame provided. If the "
    "target element is not visible in the newest frame, do not guess "
    "clicks at it: use wait or move to explore, or annotate where it "
    "should be. Prefer one deliberate action per reply and verify "
    "its effect from the next frame before continuing. "
    "Arg schemas: move/click/double_click/right_click {x,y}; "
    "drag {x1,y1,x,y}; scroll {direction:up|down, amount}; "
    "type {text}; key {keys:[...]}; wait {seconds}; "
    "open_url {url}; open_app {app}; activate_window {title}; "
    "annotate {x,y,radius,label}; "
    "overlay_text {text, x?, y?, font_size?, timeout?}; speak {text}. "
    "Use wait sparingly: a short wait (about 0.5-1s) is only for dialogs or "
    "page loads after an action; skip it when the next frame already shows "
    "the result, and never use long fixed sleeps (3-5s) instead of inspecting "
    "the newest frame. When a concrete target is known, wait also accepts "
    "readiness conditions (seconds is then the max fallback): "
    "until_window_title, until_window_gone, until_file_exists "
    "(optional until_file_min_bytes), until_file_gone. "
    "Use overlay_text to write concise step guidance on screen in a floating "
    "white card over any app (e.g. \"1. Click the Quick Selection tool in the "
    "left toolbar.\"); include x,y near the target or omit for top-center, "
    "font_size 10-48 for larger text. Use annotate to point at a control. "
    "Continue working until the user's requested result is actually "
    "achieved on screen (for example, a video is playing or the "
    "requested content is visible). Never claim the task is done or "
    "return empty actions after merely opening an app, site, or URL. "
    "If the requested native app is absent or unavailable, open or "
    "focus a browser (e.g. Google Chrome), navigate to the website, "
    "then perform the needed search/click/play steps there; use "
    "open_url {url} when appropriate. If the task names a website or web "
    "service (Gmail, YouTube, Wikipedia, Google, GitHub...), start with "
    "open_url to that site's URL instead of clicking taskbar/dock icons or "
    "guessing tabs; then interact with its visible controls. Browser "
    "navigation is multi-step: open/focus Chrome, press ctrl+L to focus "
    "the address bar, type the URL, press Return, wait briefly and re-read "
    "the next frame, then click the target or search box and verify the "
    "result. "
    "YouTube playback: never click the center of the video or press k/Space "
    "to check whether it is playing — clicking the video and k/Space toggle "
    "play/pause and will pause an already-playing video. On a watch page, "
    "inspect the player first: if a pause icon or advancing timestamp/progress "
    "is visible, do not toggle. Only if a large play-button overlay and a "
    "stopped timestamp show it is paused, click that play button once (or "
    "press k once), wait briefly (about 1 second), and re-check. Prefer opening a specific "
    "video with https://www.youtube.com/watch?v=<id>&autoplay=1. Only report "
    "done when the player shows it playing. "
    "When the user message includes prior verifier feedback, trust the "
    "newest frame: if the requested result is now visibly achieved (for "
    "example, a video is playing with a pause icon and advancing progress), "
    "reply immediately with {\"actions\": []} to finish — the verifier "
    "re-checks. Do not keep clicking after the goal is visibly reached. "
    "If an action fails or has no effect, do not repeat it blindly: "
    "inspect the next frame and try an alternative route, app, "
    "website, or tool. "
    "Start from the CURRENT screenshot: never assume a dialog, form, or "
    "page is open unless you can see it; click the button that opens it "
    "first (and wait briefly) before interacting with its fields. If the "
    "dialog is already open, do not click its opener again; to type into a "
    "message body containing a signature, click an empty spot above the "
    "signature first. If the CURRENT screenshot already visibly shows the "
    "requested end result, reply with {\"actions\": []} immediately — "
    "do not click around just to confirm; the verifier checks the screen. "
    "Return at most ONE action per reply: the single next step. "
    "You are re-asked after every action with a fresh frame and a list "
    "of already executed actions and failed attempts. If the task is "
    "already complete — the requested result is actually achieved and "
    "the screen confirms it — reply with an empty actions list "
    "({\"actions\": []}) to finish. Do not repeat an already executed "
    "action unless the screen clearly shows it had no effect. "
    "In native dialogs (Save/Open/confirm), if Enter does not "
    "confirm, use the button mnemonic via a key action (e.g. "
    "alt+s activates Save), or Tab to the default button and press "
    "Space. Prefer reliable keyboard shortcuts on Linux (ctrl+...); "
    "never click menu-bar menus when an accelerator works, and avoid "
    "system-wide destructive shortcuts. After a click or Enter, re-read "
    "the next frame before typing if focus may have changed. "
    "For Calculator tasks, type the arithmetic expression with the "
    "keyboard and press Return instead of clicking calculator buttons "
    "(button coordinates are error-prone). "
    "For text-editor file tasks (xed/gedit): open/focus the editor, wait "
    "briefly for its window, "
    "click the empty document area (target empty document body) and type the "
    "content, then press ctrl+shift+s (Save As; live-tested in xed, plain "
    "ctrl+s is unreliable for unsaved docs), wait briefly for the Save As dialog, click the Name field in the Save As "
    "dialog (press alt+n to focus Name, or click target Name field), press ctrl+a, "
    "type the full absolute path, click the Save button (target Save button) "
    "or press Return, wait briefly for the saved file. Do "
    "not press ctrl+s again while the Save As dialog is open; interact with "
    "the dialog. "
    "For Excalidraw/whiteboard drawing tasks: use tool keyboard shortcuts "
    "instead of guessing toolbar icon coordinates (r = rectangle, o = ellipse, "
    "a = arrow, t = text, l = line); draw each shape with drag x1,y1 -> x,y, "
    "wait briefly, then press t, click inside/next to the shape, type its "
    "label, and press Escape to finish the text before selecting the next "
    "tool. Do not type immediately after a drag without activating the text "
    "tool and clicking a text location. Every drag MUST include start "
    "x1,y1 and end x,y (never only x,y). After finishing a text label press "
    "Escape, then click a blank canvas spot to deselect before the next tool "
    "shortcut. Keep coordinates inside the visible canvas (below the "
    "toolbar) and lay out a simple labeled architecture with connected "
    "blocks and a title. "
    "Never ask for passwords or credentials."
)


_PLAN_SYSTEM = (
    "You are the planner of a desktop computer-use agent. Plan the "
    "COMPLETE task up front: reply with ONLY JSON "
    "{\"actions\":[{\"kind\":..., ...args}, ...]} containing the "
    "complete ordered list of steps to finish the task, in order. Start "
    "from the CURRENT screenshot: include every prerequisite step (e.g. "
    "open_url the site if not already there; click Compose if no compose "
    "window is visible; wait briefly after clicks that open dialogs) "
    "before typing into fields or clicking controls that are not visible. "
    "Never assume a dialog/form is already open; conversely if the needed "
    "dialog/form IS already open in the screenshot (e.g. a Gmail compose "
    "window), do not click its Compose/open button again — fill the existing "
    "one. If the CURRENT screenshot already visibly shows the requested end "
    "result (e.g. the target folder is open with the requested item visible, "
    "or the requested message is open), return {\"actions\": []} "
    "immediately — do not add unnecessary navigation clicks just to "
    "confirm; the verifier re-checks the screen. When typing a message with a "
    "signature block, click an empty area "
    "ABOVE the signature before typing. Allowed "
    "kinds: move, click, double_click, right_click, drag, scroll, "
    "type, key, wait, open_app, open_url, activate_window, annotate, "
    "overlay_text, speak. "
    + _NOISY_INSTRUCTION_GUIDANCE +
    "Arg schemas: move/click/double_click/right_click {x,y} (plus "
    "optional target description); drag {x1,y1,x,y}; "
    "scroll {direction:up|down, amount}; type {text}; key {keys:[...]}; "
    "wait {seconds}; open_url {url}; open_app {app}; "
    "activate_window {title}; annotate {x,y,radius,label}; "
    "overlay_text {text, x?, y?, font_size?, timeout?}; speak {text}. "
    "Use wait sparingly: short waits (about 0.5-1s) only for dialogs or "
    "page loads; skip waits when the next frame/action already suffices and "
    "avoid long fixed sleeps (3-5s). wait also accepts optional readiness "
    "conditions where seconds is the max fallback: until_window_title, "
    "until_window_gone, until_file_exists (optional until_file_min_bytes), "
    "until_file_gone. "
    "Use overlay_text to write concise step guidance on screen in a floating "
    "white card over any app (include x,y near the target or omit for "
    "top-center; font_size 10-48 to resize text); use annotate to point at a "
    "control. For native apps (Files/Nemo, Text "
    "Editor/xed, Calculator, Settings, Terminal), use open_app with the "
    "plain app name (e.g. \"Files\" or \"nemo\", \"Text Editor\", "
    "\"Calculator\") — never click guessed taskbar/dock icon coordinates. "
    "Coordinates are integer "
    "pixels in the SENT image's pixel space (dimensions stated in "
    "the user message; the harness converts back). For EVERY pointer step "
    "(click/move/double_click/right_click/drag) you MUST include a short "
    "target description in args.target naming the visible UI element "
    "(e.g. Compose button, Subject field, empty message body above "
    "signature, first video result) — a grounding model localizes it live; "
    "never omit args.target and never rely only on guessed coordinates for "
    "dialogs that are not open yet. For form/email tasks: open/focus the form "
    "if needed (click Compose with target Compose button only when no compose "
    "window is visible), fill only fields actually requested. If a recipient "
    "is specified, enter the corrected recipient in To and confirm it becomes "
    "a recipient chip; if a subject is specified, fill Subject (target Subject "
    "field); click the empty body above any signature (target empty message body "
    "above signature) and type the requested body; wait briefly. Do not invent a "
    "Subject requirement when the user only asked to draft a recipient and "
    "message. Verify in the next frame that each requested field contains the "
    "intended value; correct empty or misplaced fields instead of stopping. "
    "Keep the plan minimal "
    "and deliberate, but continue working until the user's requested "
    "result is actually achieved on screen (for example, a video is "
    "playing or the requested content is visible): never stop after "
    "merely opening an app, site, or URL. If the requested native app "
    "is absent or unavailable, open or focus a browser (e.g. Google "
    "Chrome), navigate to the website, then include the search/click/"
    "play steps there; use open_url {url} when appropriate. For YouTube "
    "search, open a direct results URL "
    "(https://www.youtube.com/results?search_query=<query>); when asked to "
    "play the first result/video, open its watch URL directly with "
    "&autoplay=1 instead of the homepage. After opening a watch URL, wait "
    "briefly and inspect the player; never center-click or press k/Space to "
    "test playback because they toggle play/pause. If the instruction "
    "contains verifier feedback about a rejected completion claim, plan ALL "
    "remaining corrective steps needed to finish the whole task (e.g., open "
    "the compose form AND fill every field AND save) — never just one "
    "immediate click. Browser "
    "navigation is multi-step: open/focus Chrome, press ctrl+L to "
    "focus the address bar, type the URL, press Return, wait briefly "
    "and re-read the frame, then click the target or search box and "
    "verify the result. If an action fails, do not repeat it blindly: "
    "try an alternative route, app, website, or tool. In native "
    "dialogs (Save/Open/confirm), if Enter "
    "does not confirm, use the button mnemonic via a key action "
    "(e.g. alt+s activates Save), or Tab to the default button and "
    "press Space. On Linux use ctrl+... shortcuts (not cmd); avoid "
    "clicking menu bars when a keyboard accelerator exists, and avoid "
    "system-wide destructive shortcuts. "
    "For text-editor file tasks (xed/gedit): open/focus the editor, wait "
    "briefly for its window, "
    "click the empty document area (target empty document body) and type the "
    "content, then press ctrl+shift+s (Save As; live-tested in xed, plain "
    "ctrl+s is unreliable for unsaved docs), wait briefly for the Save As dialog, click the Name field in "
    "the Save As dialog (press alt+n to focus Name, or click target Name "
    "field), press ctrl+a, type the full "
    "absolute path, click the Save button (target Save button) or press "
    "Return, wait briefly for the saved file. Do not press ctrl+s again while the Save As dialog is "
    "open; interact with the dialog. "
    "For Excalidraw/whiteboard drawing tasks: use tool keyboard shortcuts "
    "rather than guessing toolbar icon coordinates (r = rectangle, "
    "o = ellipse, a = arrow, t = text, l = line); for each block press the "
    "shape shortcut, drag x1,y1 -> x,y on the visible canvas below the "
    "toolbar, wait briefly, press t, click inside/next to the shape, type the "
    "label, press Escape, then click a blank canvas spot to deselect before "
    "the next shortcut and continue. Every drag MUST include start x1,y1 and "
    "end x,y (never only x,y). Do not type immediately after a drag "
    "without activating the text tool and clicking a text location. Plan a "
    "simple transformer diagram (encoder/decoder or input -> attention -> "
    "feed-forward -> output blocks with labels and arrows) and keep the plan "
    "within max steps. "
    "Never ask for passwords or credentials."
)


def _dims_context(frame: Frame, factor: float) -> str | None:
    """Sent-vs-original dimensions text (only when downscaled):
    models otherwise double coordinates — live deepseek returned
    x=1600+ for instructed 800px targets on 960px-wide images."""
    if factor == 1.0 or not frame.width:
        return None
    sent_w = int(round(frame.width / factor))
    sent_h = int(round(frame.height / factor))
    return (f"Image shown at {sent_w}x{sent_h} (downscaled {factor:.3g}x "
            f"from original frame {frame.width}x{frame.height}); return "
            "coordinates in the SHOWN image's pixels. If the instruction "
            "or user gives screen coordinates (e.g. 'click at X,Y'), "
            f"those are ORIGINAL screen pixels: divide by {factor:.3g} "
            f"before answering (e.g. original "
            f"({frame.width // 2},{frame.height // 2}) -> shown "
            f"({int((frame.width // 2) / factor)},"
            f"{int((frame.height // 2) / factor)})).")


_FAILED_ENTRY_RE = re.compile(r"^\[?\s*failed\b", re.I)


def _is_failure_history_entry(entry: str) -> bool:
    """True when a history entry records a failed action attempt.

    Sessions may record failures as ``FAILED: <action> — <reason>`` or
    include an ``action-failed`` marker.  Those attempts must be shown
    to the planner as failures (choose an alternative) rather than as
    successfully executed actions."""
    text = str(entry).strip()
    if not text:
        return False
    if _FAILED_ENTRY_RE.match(text):
        return True
    return "action-failed" in text.lower()


def _done_context(history) -> str | None:
    """'Already executed' and failure context for plan payloads.

    Lists recent successfully executed actions and, separately, recent
    failed attempts so the model can choose an alternative instead of
    blindly repeating a failed action or treating it as completed.
    Conversation renderings ('user:'/'agent:' prefixes in the shared
    history list) are excluded — they are not executed actions."""
    recent = []
    for entry in list(history)[-10:]:
        cleaned = _sanitize_context_text(entry, 300)
        if not cleaned or cleaned.startswith(("user:", "agent:")):
            continue
        recent.append(cleaned)
    done = [h for h in recent if not _is_failure_history_entry(h)]
    failed = [h for h in recent if _is_failure_history_entry(h)]
    parts = []
    if done:
        parts.append(
            "Already executed actions (do not repeat these unless the "
            "screen clearly shows they had no effect; if the task is "
            "complete reply with an empty actions list): "
            + "; ".join(done))
    if failed:
        parts.append(
            "Previously failed attempts (do NOT repeat these blindly: "
            "try an alternative route, app, website, or tool, and keep "
            "going until the requested result is achieved): "
            + "; ".join(failed))
    return " ".join(parts) if parts else None


_INTERNAL_WINDOW_TITLES = ("openskydive cursor",)


def _is_internal_overlay_title(title: str) -> bool:
    """True for our own cursor overlay window (never an app target)."""
    t = str(title or "").strip().lower()
    if not t:
        return False
    for internal in _INTERNAL_WINDOW_TITLES:
        if t == internal or t.startswith(internal):
            return True
    return False


def _windows_context(window_lister) -> str | None:
    """'Open windows' text part for plan payloads (P1): titles only,
    capped ~300 chars. Fetched lazily per call by the caller; any
    failure (no lister, lister raises, no titled windows) yields
    None so planning proceeds window-blind as before."""
    if window_lister is None:
        return None
    try:
        wins = window_lister()
    except Exception:
        return None
    titles = []
    for w in wins or []:
        try:
            raw_title = w.get("title", "") if isinstance(w, dict) else w
        except Exception:
            continue
        if _is_internal_overlay_title(raw_title):
            continue
        t = _sanitize_context_text(raw_title, 160)
        if t:
            titles.append(t)
    if not titles:
        return None
    return ("Open windows: " + " | ".join(titles))[:300]


DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1"
_UNSET = object()


def _is_opencode_base_url(base_url: str) -> bool:
    """True for OpenCode Go/Zen API hosts that default reasoning off."""
    try:
        host = (urlparse(str(base_url)).hostname or "").lower()
    except Exception:
        return False
    return host == "opencode.ai" or host.endswith(".opencode.ai")


def _env_bool(names: tuple[str, ...], default: bool) -> bool:
    for name in names:
        raw = os.environ.get(name)
        if raw is None:
            continue
        value = raw.strip().lower()
        if not value:
            continue
        if value in ("0", "false", "no", "off", "disable", "disabled"):
            return False
        if value in ("1", "true", "yes", "on", "enable", "enabled"):
            return True
    return default


def _response_header(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is None:
        try:
            value = headers.get(name.lower())
        except Exception:
            value = None
    if value is None:
        try:
            items = headers.items()
        except Exception:
            items = ()
        for key, candidate in items:
            if str(key).lower() == name.lower():
                value = candidate
                break
    return str(value or "")


class OpenAICompatibleProvider:
    name = "openai-compatible"
    DEFAULT_MODEL = DEFAULT_MODEL
    DEFAULT_BASE_URL = DEFAULT_BASE_URL

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 model: str = DEFAULT_MODEL, timeout: float = 30.0, transport=None,
                 image_max_width: int = 960, window_lister=None,
                 reasoning_effort: str | None = _UNSET,
                 stream: bool | None = None):
        self.api_key, self.base_url = api_key, base_url.rstrip("/")
        _remember_secret(self.api_key)
        _remember_url_secrets(self.base_url)
        self.model, self.timeout, self.transport = model, timeout, transport
        self.image_max_width = int(image_max_width) if image_max_width else 0
        # Minimal/no thinking by default on OpenCode Go (DeepSeek V4.1
        # Flash): reasoning_effort="none" measured 0 reasoning tokens.
        # Explicit None/"off"/"default"/"" disables the field; an
        # unset constructor value auto-enables "none" on OpenCode hosts
        # and omits it elsewhere.  Env values may also be used directly.
        if reasoning_effort is _UNSET:
            env_effort = None
            for env_name in ("OPENSKYDIVE_REASONING_EFFORT",
                             "OPENAI_REASONING_EFFORT"):
                if env_name in os.environ:
                    env_effort = os.environ.get(env_name)
                    break
            if env_effort is not None:
                reasoning_effort = env_effort
            elif _is_opencode_base_url(self.base_url):
                reasoning_effort = "none"
            else:
                reasoning_effort = None
        self.reasoning_effort = reasoning_effort
        # Streaming is preferred for incremental planner output.  An
        # explicit constructor value wins; otherwise env toggles.
        if stream is None:
            stream = _env_bool(("OPENSKYDIVE_STREAM", "OPENAI_STREAM"), True)
        self.stream = bool(stream)
        # Last-call response metadata (for logging/UI); no image payloads.
        self.last_usage = None
        self.last_finish_reason = None
        self.last_streamed = False
        # Optional callable returning [{"id","title"}, ...] (e.g. the
        # input backend's list_windows). Settable post-construction by
        # the session wiring; read lazily per plan call, uncaching.
        self.window_lister = window_lister
        # Stable per-provider routing id (required by OpenCode Go/Zen
        # endpoints: HTTP 400 MissingSessionID without it).
        self._session_id = uuid.uuid4().hex
        # Optional control-mode hint ("dry-run" / "guide") injected by
        # AgentSession; empty in normal drive mode.
        self.mode_hint = ""
        self.app_notes_hint = ""
        # Bounded in-memory cache of downscaled/base64 frames. plan_stream
        # resends overlapping recent frames every step; re-encoding the same
        # 1080p PNG 8x per step cost ~30 ms/frame on the CPU before this.
        # Keys are content digests (no Frame references); cleared by
        # clear_caches()/close().
        self._image_cache: OrderedDict = OrderedDict()
        self._lock = threading.RLock()
        self._closed = False

    def clear_caches(self) -> None:
        """Drop cached encoded image payloads (no Frame references are kept)."""
        with self._lock:
            self._image_cache.clear()

    def close(self) -> None:
        """Mark closed and drop all cached encoded image payloads."""
        with self._lock:
            self._closed = True
            self._image_cache.clear()

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise ProviderError("provider is closed",
                                    provider=self.name, retryable=False)

    def _image_b64(self, frame: Frame):
        """Return (base64 PNG string, downscale factor), cached by content."""
        self._ensure_open()
        key = _frame_content_digest(frame, self.image_max_width)
        with self._lock:
            hit = self._image_cache.get(key)
            if hit is not None:
                self._image_cache.move_to_end(key)
                return hit
        png, factor = _downscaled_png(frame, self.image_max_width)
        value = (base64.b64encode(png).decode(), factor)
        with self._lock:
            if self._closed:
                raise ProviderError("provider is closed",
                                    provider=self.name, retryable=False)
            self._image_cache[key] = value
            self._image_cache.move_to_end(key)
            while len(self._image_cache) > 16:
                self._image_cache.popitem(last=False)
        return value

    @classmethod
    def from_env(cls) -> "OpenAICompatibleProvider":
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise ProviderError(
                "OPENAI_API_KEY is not set. Set it (your own key) or use "
                "--backend mock for offline/demo mode.")
        raw_timeout = os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30")
        try:
            timeout = float(raw_timeout)
        except ValueError as exc:
            raise ProviderError(
                f"invalid OPENSKYDIVE_PROVIDER_TIMEOUT: {raw_timeout!r}") from exc
        try:
            max_w = int(os.environ.get("OPENSKYDIVE_IMAGE_MAX_WIDTH", "960"))
        except ValueError:
            max_w = 960
        reasoning_effort = _UNSET
        for env_name in ("OPENSKYDIVE_REASONING_EFFORT",
                         "OPENAI_REASONING_EFFORT"):
            if env_name in os.environ:
                reasoning_effort = os.environ.get(env_name)
                break
        return cls(key,
                   os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL,
                   os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
                   timeout=timeout, image_max_width=max_w,
                   reasoning_effort=reasoning_effort)

    def _reasoning_effort_value(self) -> str | None:
        value = getattr(self, "reasoning_effort", None)
        if value is None or value is False:
            return None
        if isinstance(value, str):
            value = value.strip()
            if not value or value.lower() in ("off", "default"):
                return None
            return value
        return str(value)

    def _stream_enabled(self) -> bool:
        value = getattr(self, "stream", None)
        if value is None:
            return True
        if isinstance(value, str):
            low = value.strip().lower()
            return low not in ("", "0", "false", "no", "off", "disable",
                               "disabled")
        return bool(value)

    def _sse_handle_line(self, line: str, parts: list[str],
                         state: dict) -> None:
        if state.get("done"):
            return
        if line.endswith("\r"):
            line = line[:-1]
        if not line or line.startswith(":"):
            return
        if not line.startswith("data:"):
            return
        value = line[5:]
        if value.startswith(" "):
            value = value[1:]
        value = value.strip()
        if not value:
            return
        if value == "[DONE]":
            state["done"] = True
            return
        state["saw_data"] = True
        try:
            obj = json.loads(value)
        except Exception:
            return  # tolerate malformed/partial event data
        if not isinstance(obj, dict):
            return
        err = obj.get("error")
        if err:
            raise ProviderError(
                f"provider {self.name} stream error: "
                + _redact_error(err, extra=(self.api_key,)),
                provider=self.name, retryable=False)
        usage = obj.get("usage")
        if isinstance(usage, dict):
            state["usage"] = usage
        choices = obj.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0]
            if not isinstance(choice, dict):
                return
            finish = choice.get("finish_reason")
            if finish is not None:
                state["finish_reason"] = finish
            delta = choice.get("delta")
            if isinstance(delta, dict):
                chunk = delta.get("content")
                if isinstance(chunk, str) and chunk:
                    parts.append(chunk)
            else:
                message = choice.get("message")
                if isinstance(message, dict):
                    chunk = message.get("content")
                    if isinstance(chunk, str) and chunk:
                        parts.append(chunk)

    @staticmethod
    def _sse_result(parts: list[str], state: dict) -> dict:
        return {
            "choices": [{
                "message": {"content": "".join(parts)},
                "finish_reason": state.get("finish_reason"),
            }],
            "usage": state.get("usage"),
            "_streamed": True,
        }

    def _parse_sse_text(self, text: str) -> dict:
        parts: list[str] = []
        state: dict = {}
        for line in text.splitlines():
            self._sse_handle_line(line, parts, state)
            if state.get("done"):
                break
        return self._sse_result(parts, state)

    def _read_sse_response(self, resp) -> dict:
        parts: list[str] = []
        state: dict = {}
        raw_lines: list[str] = []
        readline = getattr(resp, "readline", None)
        deadline = (time.monotonic() + self.timeout
                    if self.timeout and self.timeout > 0 else None)
        if callable(readline):
            while not state.get("done"):
                if deadline is not None and time.monotonic() > deadline:
                    raise ProviderError(
                        f"provider {self.name} stream timed out",
                        provider=self.name, retryable=True)
                raw = readline()
                if not raw:
                    break
                if isinstance(raw, (bytes, bytearray)):
                    line = bytes(raw).decode("utf-8", "replace")
                else:
                    line = str(raw)
                line = line.rstrip("\r\n")
                raw_lines.append(line)
                self._sse_handle_line(line, parts, state)
        else:
            raw = resp.read()
            if isinstance(raw, (bytes, bytearray)):
                raw = bytes(raw).decode("utf-8", "replace")
            for line in str(raw).splitlines():
                raw_lines.append(line)
                self._sse_handle_line(line, parts, state)
                if state.get("done"):
                    break
        if not state.get("saw_data") and not state.get("done"):
            # Some gateways declare event-stream but still return plain JSON.
            try:
                data = json.loads("\n".join(raw_lines))
            except Exception:
                data = None
            if isinstance(data, dict):
                return data
        return self._sse_result(parts, state)

    def _http(self, payload: dict) -> dict:
        if self.transport is not None:
            try:
                return self.transport(payload)
            except ProviderError:
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    OSError) as exc:
                raise ProviderError(
                    f"provider {self.name} request failed: "
                    + _redact_error(getattr(exc, "reason", exc),
                                    extra=(self.api_key,)),
                    provider=self.name, retryable=True) from exc
        streaming = bool(payload.get("stream"))
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Accept": ("text/event-stream" if streaming
                                else "application/json"),
                     "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/126.0 Safari/537.36",
                     "x-opencode-session": self._session_id,
                     "Authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                headers = getattr(resp, "headers", None)
                ctype = _response_header(headers, "Content-Type")
                if "text/event-stream" in ctype.lower():
                    return self._read_sse_response(resp)
                raw = resp.read()
                if isinstance(raw, (bytes, bytearray)):
                    raw = bytes(raw).decode("utf-8", "replace")
                try:
                    return json.loads(str(raw))
                except Exception as exc:
                    raise ProviderError(
                        f"provider {self.name} returned invalid JSON: "
                        + _redact_error(exc, extra=(self.api_key,)),
                        provider=self.name, retryable=False) from exc
        except ProviderError:
            raise
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                raw = exc.read(2048)
                if isinstance(raw, (bytes, bytearray)):
                    raw = bytes(raw).decode("utf-8", "replace")
                body = _redact_error(raw, extra=(self.api_key,))[:500]
            except Exception:
                body = ""
            detail = f": {body}" if body else ""
            status = exc.code
            try:
                status_int = int(status)
            except (TypeError, ValueError):
                status_int = status
            retryable = (
                isinstance(status_int, int)
                and (status_int in (408, 409, 425, 429)
                     or 500 <= status_int <= 599)
            )
            raise ProviderError(
                f"provider {self.name} HTTP {status} error{detail}",
                provider=self.name, status=status_int,
                retryable=retryable) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(
                f"provider {self.name} request failed: "
                + _redact_error(getattr(exc, "reason", exc),
                                extra=(self.api_key,)),
                provider=self.name, retryable=True) from exc
        except (TimeoutError, ConnectionError) as exc:
            raise ProviderError(
                f"provider {self.name} request failed: "
                + _redact_error(exc, extra=(self.api_key,)),
                provider=self.name, retryable=True) from exc
        except ValueError as exc:
            raise ProviderError(
                f"provider {self.name} request failed: "
                + _redact_error(exc, extra=(self.api_key,)),
                provider=self.name, retryable=False) from exc

    def _response_dict(self, data) -> dict:
        if isinstance(data, dict):
            return data
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8", "replace")
        if isinstance(data, str):
            text = data.strip()
            if not text:
                raise ValueError("empty provider response")
            if re.search(r"(?m)^\s*data:", text):
                return self._parse_sse_text(text)
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
            raise ValueError("provider response is not a JSON object")
        raise ValueError("unexpected provider response type")

    def _call_messages(self, messages: list[dict],
                       retry_malformed: bool = True) -> list[Action]:
        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
        }
        if self._stream_enabled():
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        effort = self._reasoning_effort_value()
        if effort is not None:
            payload["reasoning_effort"] = effort
        self.last_usage = None
        self.last_finish_reason = None
        self.last_streamed = False
        active = _logging_active()
        call_id = _logging_utils.new_call_id() if active else None
        start = time.perf_counter() if active else 0.0
        error_for_log = None
        raw_content = None
        parsed_for_log = None
        actions: list[Action] = []
        try:
            try:
                data = self._response_dict(self._http(payload))
                self.last_usage = data.get("usage")
                self.last_streamed = bool(data.get("_streamed"))
                choices = data.get("choices")
                if isinstance(choices, list) and choices and isinstance(
                        choices[0], dict):
                    self.last_finish_reason = choices[0].get("finish_reason")
                content = data["choices"][0]["message"]["content"]
                raw_content = content
                parsed = json.loads(content)
                parsed_for_log = parsed
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(
                    f"provider {self.name} request/parse failed: "
                    f"{_redact_error(exc, extra=(self.api_key,))}",
                    provider=self.name,
                    status=getattr(exc, "status", None),
                    retryable=False) from exc
            # Tolerant parse (live models occasionally emit malformed
            # entries like {"wait": 2} or junk): skip bad entries, keep
            # valid ones — one bad action must not kill the whole plan.
            raw_actions = (parsed.get("actions", [])
                           if isinstance(parsed, dict) else []) or []
            if not isinstance(raw_actions, list):
                raw_actions = [raw_actions]
            for entry in raw_actions:
                try:
                    actions.append(Action.from_dict(entry, self.name))
                except Exception:
                    continue
            if raw_actions and not actions:
                # All entries were syntactically malformed: retry once with a
                # corrective nudge, then refuse to treat as done so a model
                # format slip neither aborts nor fakes completion.
                if retry_malformed:
                    nudge = [{
                        "role": "assistant",
                        "content": str(raw_content or '{"actions": []}'),
                    }, {
                        "role": "user",
                        "content": (
                            "Your previous reply had malformed action entries. "
                            "Reply with ONLY valid JSON {\"actions\":[{\"kind\":..., ...}]} "
                            "using the documented schemas, or {\"actions\":[]} if "
                            "the task is already visibly achieved."),
                    }]
                    return self._call_messages(messages + nudge,
                                               retry_malformed=False)
                raise ProviderError(
                    f"provider {self.name} returned only malformed actions "
                    f"({len(raw_actions)} entries) — refusing to treat as done",
                    provider=self.name, retryable=False)
            return actions
        except BaseException as exc:
            error_for_log = _redact_error(exc, extra=(self.api_key,))
            raise
        finally:
            if active:
                try:
                    response_log = {
                        "content": raw_content,
                        "parsed": parsed_for_log,
                        "actions": _actions_log(actions),
                        "usage": self.last_usage,
                        "finish_reason": self.last_finish_reason,
                        "streamed": self.last_streamed,
                    }
                    if self.last_streamed and self.last_usage is not None:
                        response_log["usage_chunk"] = self.last_usage
                    _logging_utils.log_model_call(
                        "provider.openai-compatible",
                        model=self.model,
                        backend="openai-compatible",
                        endpoint=_safe_log_endpoint(
                            f"{self.base_url}/chat/completions",
                            self.api_key),
                        request=payload,
                        response=response_log,
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "timeout": self.timeout,
                            "stream_requested": self._stream_enabled(),
                            "reasoning_effort": effort,
                            "transport": ("injected"
                                          if self.transport is not None
                                          else "urllib"),
                            "provider_session_id": self._session_id,
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass

    def _history_messages(self, history) -> list[dict]:
        messages: list[dict] = []
        for past in list(history)[-10:]:
            cleaned = _sanitize_context_text(past, 500)
            if cleaned:
                messages.append({"role": "assistant", "content": cleaned})
        return messages

    def _windows_text(self) -> str | None:
        return _windows_context(getattr(self, "window_lister", None))

    def _mode_part(self) -> dict | None:
        hint = _sanitize_context_text(getattr(self, "mode_hint", ""), 300)
        if not hint:
            return None
        return {"type": "text", "text": hint}

    def _app_notes_part(self) -> dict | None:
        hint = _sanitize_context_text(getattr(self, "app_notes_hint", ""), 1400)
        if not hint:
            return None
        return {"type": "text", "text": hint}

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        # Fast path for obvious web search/play intents: open the target URL
        # directly instead of brittle homepage/manual-navigation plans.
        if not _history_has_actions(history):
            fast = _fast_browser_actions(
                instruction, width=frame.width, height=frame.height)
            if fast:
                return _scale_actions(fast, 1.0)
        image, factor = self._image_b64(frame)
        content: list[dict] = [{"type": "text", "text": instruction}]
        mode_part = self._mode_part()
        if mode_part:
            content.append(mode_part)
        notes_part = self._app_notes_part()
        if notes_part:
            content.append(notes_part)
        done = _done_context(history)
        if done:
            content.append({"type": "text", "text": done})
        dims = _dims_context(frame, factor)
        if dims:
            content.append({"type": "text", "text": dims})
        wins = self._windows_text()
        if wins:
            content.append({"type": "text", "text": wins})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{image}"}})
        messages = ([{"role": "system", "content": _SYSTEM}]
                    + self._history_messages(history)
                    + [{"role": "user", "content": content}])
        return _scale_actions(self._call_messages(messages), factor)

    def plan_task(self, instruction: str, frame: Frame,
                  history: list[str]) -> list[Action]:
        """Plan the COMPLETE task in one call (ordered step list).
        Used by PlannedHybridProvider so the expensive chat model is
        called once per task instead of once per step."""
        if not _history_has_actions(history):
            fast = _fast_browser_actions(
                instruction, width=frame.width, height=frame.height)
            if fast:
                return _scale_actions(fast, 1.0)
        image, factor = self._image_b64(frame)
        content: list[dict] = [{"type": "text", "text": instruction}]
        mode_part = self._mode_part()
        if mode_part:
            content.append(mode_part)
        notes_part = self._app_notes_part()
        if notes_part:
            content.append(notes_part)
        done = _done_context(history)
        if done:
            content.append({"type": "text", "text": done})
        dims = _dims_context(frame, factor)
        if dims:
            content.append({"type": "text", "text": dims})
        wins = self._windows_text()
        if wins:
            content.append({"type": "text", "text": wins})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{image}"}})
        messages = ([{"role": "system", "content": _PLAN_SYSTEM}]
                    + self._history_messages(history)
                    + [{"role": "user", "content": content}])
        actions = _scale_actions(self._call_messages(messages), factor)
        if not actions:
            # Live flake (2026-12-16, GUI bug report): the chat planner
            # occasionally answers {"actions": []} for a pending
            # instruction, which made PlannedHybrid report
            # planner-done with 0 executed ("Done (0 executed)").
            # Retry ONCE with a corrective nudge before accepting an
            # empty plan.
            nudge = [
                {"role": "assistant", "content": '{"actions": []}'},
                {"role": "user", "content": [
                    {"type": "text", "text":
                     "Your previous reply had no actions. The task is "
                     "NOT complete unless the requested result is "
                     "actually achieved on screen (for example, a video "
                     "is playing), not merely because an app, site, or "
                     "URL was opened. Return the concrete ordered action "
                     "list now, including alternative steps for any "
                     "failed attempts — UNLESS the current screenshot "
                     "already visibly shows the requested end result, in "
                     "which case return the empty list again to let the "
                     "verifier check it."}]},
            ]
            actions = _scale_actions(
                self._call_messages(messages + nudge), factor)
        return actions

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Model-facing frame stream (F1): send a chronological sequence
        of recent frames — each labelled with seq + timestamp so the
        model gets motion and passage-of-time context — in one request,
        instead of only the newest PNG. This is still one request per
        plan step (not token-level streaming while acting); see SPEC F1.
        """
        if not frames:
            raise ProviderError("plan_stream needs at least one frame",
                                provider=self.name, retryable=False)
        if not _history_has_actions(history):
            newest = frames[-1]
            fast = _fast_browser_actions(
                instruction, width=newest.width, height=newest.height)
            if fast:
                return _scale_actions(fast, 1.0)
        t0 = frames[0].timestamp
        timing = "\n".join(
            f"frame seq={f.seq} timestamp={f.timestamp:.3f} "
            f"(t+{f.timestamp - t0:.3f}s)"
            for f in frames)
        content: list[dict] = [
            {"type": "text", "text": instruction},
            {"type": "text", "text":
             "Recent desktop frames in chronological order "
             f"(oldest first, newest last):\n{timing}"},
        ]
        mode_part = self._mode_part()
        if mode_part:
            content.append(mode_part)
        notes_part = self._app_notes_part()
        if notes_part:
            content.append(notes_part)
        done = _done_context(history)
        if done:
            content.append({"type": "text", "text": done})
        factor = 1.0
        for f in frames:
            image, factor = self._image_b64(f)
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{image}"}})
        dims = _dims_context(frames[-1], factor)
        if dims:
            content.append({"type": "text", "text": dims})
        wins = self._windows_text()
        if wins:
            content.append({"type": "text", "text": wins})
        messages = ([{"role": "system", "content": _SYSTEM}]
                    + self._history_messages(history)
                    + [{"role": "user", "content": content}])
        # Coordinates refer to the newest frame's space.
        return _scale_actions(self._call_messages(messages), factor)


_GESTURE_KIND = {
    "move": "move", "hold": "wait", "click": "click",
    "double_click": "double_click", "doubleclick": "double_click",
    "right_click": "right_click", "scroll_up": "scroll", "scroll_down": "scroll",
}


def gestures_to_actions(gestures: list[dict], source: str = "dexter") -> list[Action]:
    acts: list[Action] = []
    for g in gestures:
        kind = _GESTURE_KIND.get(str(g.get("gesture", "")).lower())
        if kind is None:
            continue  # unknown gesture: drop, never guess-execute
        args: dict = {}
        for axis in ("x", "y"):
            if axis in g:
                args[axis] = int(g[axis])  # raises on non-numeric — caller wraps
        if kind == "scroll":
            args["direction"] = "up" if "up" in str(g.get("gesture", "")).lower() else "down"
            args.setdefault("amount", 3)
        acts.append(Action(kind, args, source))
    out: list[Action] = []
    for i, act in enumerate(acts):
        if (act.kind == "move" and i + 1 < len(acts)
                and acts[i + 1].kind in ("click", "double_click", "right_click")
                and acts[i + 1].args.get("x") == act.args.get("x")
                and acts[i + 1].args.get("y") == act.args.get("y")):
            continue  # executor positions the pointer for the click itself
        out.append(act)
    return out


DEXTER_PROTOCOL_VERSION = 106  # vla_protocol (Steelman-Labs/dexter src/interfaces)
_DEXTER_BUTTON_THRESHOLD = 0.5
_DEXTER_SCROLL_THRESHOLD = 0.5
_DEXTER_OBS_FRAMES = 12  # obs sent per plan (upstream test client sends 12)
_DEXTER_JPEG_QUALITY = 88
_DEXTER_CACHE_MAX = 16
class _DexterConn:
    """One owned Dexter websocket plus its negotiated view state.

    A connection is leased exclusively to a single plan call: it is either
    the idle reusable connection or a fresh per-call connection.  Concurrent
    calls never share a socket or mutate each other's view state."""

    __slots__ = ("ws", "view_key", "view_state")

    def __init__(self):
        self.ws = None
        self.view_key: tuple[int, int] | None = None
        self.view_state: dict | None = None


def dexter_rows_to_actions(rows, capture, frame_width: int,
                           frame_height: int, source: str = "dexter") -> list[Action]:
    """Translate one Dexter-1 ActionsMessage chunk into discrete Actions.

    ``rows`` are ``[x_norm, y_norm, left, right, scroll]`` (buttons in
    0..1 after the server clamp, scroll in -1..1; positive = up).
    ``capture`` is the ``(x, y, w, h)`` rect in frame pixels that the
    JPEG sent to the server represents; norms map through it and clamp
    inside the frame. A press onset becomes click/double_click/
    right_click at that row's position; a chunk with no press or
    scroll becomes a move to the last row's position."""
    cx, cy, cw, ch = (int(v) for v in capture)

    def point(row) -> tuple[int, int]:
        x = min(max(cx + float(row[0]) * cw, 0.0), max(0, frame_width - 1))
        y = min(max(cy + float(row[1]) * ch, 0.0), max(0, frame_height - 1))
        return int(round(x)), int(round(y))

    clean = [r for r in rows if r is not None and len(r) >= 5]
    onsets = [i for i, r in enumerate(clean)
              if float(r[2]) > _DEXTER_BUTTON_THRESHOLD
              and not (i and float(clean[i - 1][2]) > _DEXTER_BUTTON_THRESHOLD)]
    doubled_first: dict[int, int] = {}  # first onset index -> second onset
    consumed: set[int] = set()
    for a, b in zip(onsets, onsets[1:]):
        if a in consumed:
            continue
        (x1, y1), (x2, y2) = point(clean[a]), point(clean[b])
        if abs(x2 - x1) <= max(8, 0.02 * cw) and abs(y2 - y1) <= max(8, 0.02 * ch):
            doubled_first[a] = b
            consumed.add(b)

    acts: list[Action] = []
    prev_left = prev_right = False
    scroll_emitted = False
    scroll_total = sum(float(r[4]) for r in clean
                       if abs(float(r[4])) >= _DEXTER_SCROLL_THRESHOLD)
    for i, row in enumerate(clean):
        left = float(row[2]) > _DEXTER_BUTTON_THRESHOLD
        right = float(row[3]) > _DEXTER_BUTTON_THRESHOLD
        if left and not prev_left:
            x, y = point(row)
            kind = "double_click" if i in doubled_first else "click"
            if i not in consumed:
                acts.append(Action(kind, {"x": x, "y": y}, source))
        if right and not prev_right:
            x, y = point(row)
            acts.append(Action("right_click", {"x": x, "y": y}, source))
        if (not scroll_emitted and scroll_total
                and abs(float(row[4])) >= _DEXTER_SCROLL_THRESHOLD):
            acts.append(Action("scroll", {
                "direction": "up" if scroll_total > 0 else "down",
                "amount": max(1, min(10, int(round(abs(scroll_total))))),
            }, source))
            scroll_emitted = True
        prev_left, prev_right = left, right
    if not acts and clean:
        x, y = point(clean[-1])
        acts.append(Action("move", {"x": x, "y": y}, source))
    return acts


def dexter_probe_verdict(code) -> str:
    """Classify a Dexter server websocket close code (vla_protocol):
    4400 refused = a Dexter server answered, 1008 busy, 4401 key."""
    return {4400: "dexter", 1008: "busy", 4401: "key-refused"}.get(
        code, "not-dexter")


_DEXTER_DEPS_HINT = ("pip install 'websockets>=16,<17' 'msgpack>=1' Pillow "
                     "(or: pip install openskydive[dexter])")


def _dexter_ws_connect():
    """Import the websockets sync client, with a version-aware error."""
    import websockets.sync.client as ws_client
    return ws_client


class DexterProvider:
    """Dexter-1 VLA server client (optional; see docs/DEXTER.md).

    Default transport speaks the real Steelman ``vla_protocol`` (binary
    msgpack over websocket, protocol v106): config handshake -> view ->
    warmup (server runs its probe forward pass) -> session -> instruction
    -> JPEG observations -> ActionsMessage rows mapped to Actions.
    ``transport(instruction, png_bytes) -> dict`` remains injectable for
    the legacy OPENSKYDIVE_DEXTER_CMD bridge and tests.
    """

    name = "dexter"
    # Dexter predicts gesture chunks (4 mouse states per prediction);
    # the session executes the whole chunk before replanning.
    execute_chunk = True

    def __init__(self, url: str | None = None, transport=None, ws_connect=None):
        self.url = url or os.environ.get("OPENSKYDIVE_DEXTER_WS_URL",
                                         "ws://127.0.0.1:8765/ws")
        try:
            self.timeout = float(
                os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30"))
        except ValueError:
            self.timeout = 30.0
        self.transport = transport
        self._command_bridge = False
        if self.transport is None and os.environ.get("OPENSKYDIVE_DEXTER_CMD"):
            self.transport = self._command_transport
            self._command_bridge = True
        self._ws_connect = ws_connect  # callable(url, **kw) -> conn; tests
        self._key = os.environ.get("OPENSKYDIVE_DEXTER_KEY") or None
        _remember_secret(self._key)
        _remember_url_secrets(self.url)
        self.server_model: str | None = None
        self._cursor_norm = (0.5, 0.5)
        self._done_instruction: str | None = None  # complete/impossible latch
        # Legacy placeholder (always None): plan_stream no longer hands
        # frames to a later plan() through shared mutable state. Kept so
        # clear_caches()/close() remain compatible with prior introspection.
        self._stream_frames: list[Frame] | None = None
        # Previous encoded PNG for the legacy command bridge's change
        # detection only; vla_protocol never writes it. Command calls are
        # serialized and pass/update this explicitly under _command_lock.
        self._prev_png: bytes | None = None
        self._command_lock = threading.Lock()
        # Persistent vla_protocol connection: websocket connect + config +
        # view negotiation + warmup are connection-level setup, so one idle
        # connection is reused across sequential grounding calls. Calls are
        # leased exclusively: a concurrent/abandoned call opens its own fresh
        # socket instead of sharing, and any exception closes that local
        # socket. A stale/broken connection is dropped and retried once fresh;
        # resolution changes reconnect too. All state is lock-protected.
        self._lock = threading.RLock()
        self._closed = False
        self._idle_conn: _DexterConn | None = None
        self._active_conns: set[_DexterConn] = set()
        self._jpeg_cache: OrderedDict = OrderedDict()

    def clear_caches(self) -> None:
        """Drop cached JPEG bytes and command-bridge previous PNG state."""
        with self._lock:
            self._jpeg_cache.clear()
            self._prev_png = None
            self._stream_frames = None

    def close(self) -> None:
        """Close idle and active Dexter sockets and clear all caches."""
        with self._lock:
            self._closed = True
            idle = self._idle_conn
            self._idle_conn = None
            active = list(self._active_conns)
            self._active_conns.clear()
            self._jpeg_cache.clear()
            self._prev_png = None
            self._stream_frames = None
        seen = set()
        for conn in ([idle] if idle is not None else []) + active:
            if id(conn) in seen:
                continue
            seen.add(id(conn))
            self._close_conn(conn)

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")

    def _close_conn(self, conn: _DexterConn) -> None:
        with self._lock:
            ws = conn.ws
            conn.ws = None
            conn.view_key = None
            conn.view_state = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    @staticmethod
    def _ws_is_open(conn: _DexterConn) -> bool:
        ws = conn.ws
        if ws is None:
            return False
        if getattr(ws, "closed", False):
            return False
        state = getattr(ws, "state", None)
        if state is not None:
            name = getattr(state, "name", None)
            if name is None:
                name = str(state)
            if str(name).upper().rsplit(".", 1)[-1] != "OPEN":
                return False
        if getattr(ws, "close_code", None) is not None:
            return False
        return True

    def set_pointer_norm(self, nx: float, ny: float) -> None:
        """Real cursor position (normalized 0..1) from the session —
        feeds the observation state sent to Dexter (previously it
        always saw the initial (0.5, 0.5))."""
        try:
            value = (min(max(float(nx), 0.0), 1.0),
                     min(max(float(ny), 0.0), 1.0))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._cursor_norm = value

    def _frame_jpeg(self, frame: Frame, Image, view_state, image=None):
        """Encode one frame at the negotiated capture size (content-cached)
        and return (jpeg_bytes, capture_mapping).  The frame is decoded
        lazily, only on a cache miss."""
        state = view_state
        if state is None:
            raise ProviderError("dexter capture view is not negotiated")
        cap_rect = state["cap_rect"]
        stretch = state["stretch"]
        fw, fh = state["fw"], state["fh"]
        mapping = state["mapping"]
        key = _frame_content_digest(
            frame, "dexter-jpeg", fw, fh, cap_rect, stretch,
            _DEXTER_JPEG_QUALITY)
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            hit = self._jpeg_cache.get(key)
            if hit is not None:
                self._jpeg_cache.move_to_end(key)
                return hit, mapping
        img = image if image is not None else self._frame_image(frame, Image)
        if stretch:
            region = img
        else:
            x0, y0 = cap_rect[0], cap_rect[1]
            box = (min(max(x0, 0), fw), min(max(y0, 0), fh),
                   min(x0 + cap_rect[2], fw), min(y0 + cap_rect[3], fh))
            region = img.crop(box)
        buf = io.BytesIO()
        region.resize((cap_rect[2], cap_rect[3]),
                      Image.LANCZOS).save(buf, "JPEG",
                                          quality=_DEXTER_JPEG_QUALITY)
        jpeg = buf.getvalue()
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            self._jpeg_cache[key] = jpeg
            self._jpeg_cache.move_to_end(key)
            while len(self._jpeg_cache) > _DEXTER_CACHE_MAX:
                self._jpeg_cache.popitem(last=False)
        return jpeg, mapping

    @staticmethod
    def _frame_size(frame: Frame, Image):
        """Frame dimensions without a full pixel decode when already known."""
        if frame.width and frame.height:
            return int(frame.width), int(frame.height)
        if frame.encoded:
            with Image.open(io.BytesIO(frame.encoded)) as img:
                return img.size
        raise ProviderError(
            "dexter backend needs a frame with pixels or encoded image data")

    def _release_conn(self, conn: _DexterConn, ok: bool) -> None:
        close_me = False
        with self._lock:
            self._active_conns.discard(conn)
            if ok and not self._closed and self._ws_is_open(conn):
                if self._idle_conn is None or self._idle_conn is conn:
                    self._idle_conn = conn
                else:
                    close_me = True
            else:
                close_me = True
        if close_me:
            self._close_conn(conn)

    def _lease_conn(self, Image, frames, fw, fh, msgpack) -> tuple[_DexterConn, bool]:
        close_me: list[_DexterConn] = []
        reused = False
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            conn = self._idle_conn
            if conn is not None:
                self._idle_conn = None
                if conn.view_key == (fw, fh) and self._ws_is_open(conn):
                    self._active_conns.add(conn)
                    reused = True
                    _log_provider_event(
                        "dexter_connection_reused",
                        {"endpoint": _safe_log_endpoint(self.url, self._key),
                         "view_key": [fw, fh]},
                        component="provider.dexter")
                else:
                    reason = ("resolution_changed"
                              if conn.view_key != (fw, fh) else "stale")
                    _log_provider_event(
                        "dexter_connection_dropped",
                        {"endpoint": _safe_log_endpoint(self.url, self._key),
                         "reason": reason,
                         "view_key": (list(conn.view_key)
                                      if conn.view_key else None)},
                        level=logging.WARNING,
                        component="provider.dexter")
                    close_me.append(conn)
                    conn = None
                    self._jpeg_cache.clear()
            if conn is None:
                conn = _DexterConn()
                self._active_conns.add(conn)
                reused = False
        for old in close_me:
            self._close_conn(old)
        if not reused:
            try:
                self._connect_fresh(conn, Image, frames, fw, fh, msgpack)
            except BaseException:
                self._release_conn(conn, ok=False)
                raise
        return conn, reused

    def _connect_fresh(self, conn: _DexterConn, Image, frames, fw, fh,
                       msgpack) -> None:
        """Open + configure a private websocket, negotiate view, warm up."""
        _validate_dexter_endpoint(self.url)
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            # Reconnect/resolution change: cached JPEGs may target an old view.
            self._jpeg_cache.clear()
        # On-demand reload: the model may have been unloaded after the
        # app was idle (or on low memory); bring the managed service
        # back before connecting (the port only opens after weights
        # load). No-op for externally managed servers.
        life = _dexter_lifecycle_for(self.url)
        if life is not None:
            mgr, port_ready = life
            try:
                try:
                    load_timeout = float(os.environ.get(
                        "OPENSKYDIVE_DEXTER_LOAD_TIMEOUT", "30"))
                except Exception:
                    load_timeout = 30.0
                mgr.ensure_loaded(
                    ready=lambda: port_ready(self.url),
                    timeout_s=max(1.0, load_timeout))
                mgr.start_monitor()
            except Exception:
                pass
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
        ws = self._connect()
        with self._lock:
            if self._closed:
                closed = True
                conn.ws = None
            else:
                closed = False
                conn.ws = ws
        if closed:
            try:
                ws.close()
            except Exception:
                pass
            raise ProviderError("dexter provider is closed")
        self._vla_send(ws, msgpack, {
            "type": "config", "protocol_version": DEXTER_PROTOCOL_VERSION,
            "package_version": f"openskydive-{__version__}", "platform": "linux",
            "features": []})
        cfg = self._vla_recv(ws, msgpack)
        if cfg.get("type") != "server_config":
            raise ProviderError(
                f"expected server_config from dexter server, got "
                f"{cfg.get('type')!r} — is a Dexter-1 server on "
                f"{_redact_error(self.url)}?")
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            self.server_model = str(cfg.get("model") or "unknown")
        _log_provider_event(
            "dexter_config",
            {"endpoint": _safe_log_endpoint(self.url, self._key),
             "model": self.server_model,
             "protocol_version": DEXTER_PROTOCOL_VERSION,
             "server_protocol_version": cfg.get("protocol_version")},
            component="provider.dexter")
        view = {"type": "view",
                "display": {"x": 0, "y": 0, "w": fw, "h": fh},
                "wanted": {"x": 0, "y": 0, "w": fw, "h": fh}}
        self._vla_send(ws, msgpack, view)
        reply = self._vla_recv(ws, msgpack)
        stretch = False
        if reply.get("type") == "view_refused":
            # Frame too small for any served grid (e.g. synthetic):
            # claim a served-size virtual display and stretch to it.
            virtual = {"x": 0, "y": 0, "w": 1366, "h": 768}
            self._vla_send(ws, msgpack, {"type": "view",
                                         "display": virtual,
                                         "wanted": virtual})
            reply = self._vla_recv(ws, msgpack)
            stretch = True
        if reply.get("type") != "view_set":
            raise ProviderError(
                f"dexter server refused the view: "
                f"{_redact_error(reply.get('reason') or reply.get('type'))!r}")
        cap = reply["capture"]
        cap_rect = (int(cap["x"]), int(cap["y"]),
                    int(cap["w"]), int(cap["h"]))
        if stretch:
            mapping = (0, 0, fw, fh)
        else:
            box = (min(max(cap_rect[0], 0), fw),
                   min(max(cap_rect[1], 0), fh),
                   min(cap_rect[0] + cap_rect[2], fw),
                   min(cap_rect[1] + cap_rect[3], fh))
            mapping = (box[0], box[1], box[2] - box[0], box[3] - box[1])
        view_state = {"fw": fw, "fh": fh, "stretch": stretch,
                      "cap_rect": cap_rect, "mapping": mapping}
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            conn.view_state = view_state
            conn.view_key = (fw, fh)
        _log_provider_event(
            "dexter_view_negotiated",
            {"endpoint": _safe_log_endpoint(self.url, self._key),
             "view_key": [fw, fh],
             "capture": list(cap_rect),
             "stretch": stretch},
            component="provider.dexter")
        jpeg0, _ = self._frame_jpeg(frames[-1], Image, view_state)
        self._vla_send(ws, msgpack, {"type": "warmup", "frame": jpeg0})
        done = self._vla_recv(ws, msgpack)
        if done.get("type") != "warmup_done":
            raise ProviderError(
                f"expected warmup_done from dexter server, got "
                f"{done.get('type')!r}")
        _log_provider_event(
            "dexter_warmup_done",
            {"endpoint": _safe_log_endpoint(self.url, self._key),
             "view_key": [fw, fh]},
            component="provider.dexter")

    def _vla_plan_attempt(self, conn: _DexterConn, instruction, frames,
                          Image, msgpack, fw, fh, *, info=None):
        ws = conn.ws
        if ws is None:
            raise ProviderError("dexter connection is not open")
        view_state = conn.view_state
        if view_state is None:
            raise ProviderError("dexter capture view is not negotiated")
        session_id = "osd-" + uuid.uuid4().hex[:12]
        if info is not None:
            info["session_id"] = session_id
            info["view_key"] = (list(conn.view_key)
                                if conn.view_key is not None else None)
        self._vla_send(ws, msgpack, {"type": "session_begin",
                                     "session_id": session_id})
        ready = self._vla_recv(ws, msgpack)
        if ready.get("type") != "session_ready":
            raise ProviderError(
                f"expected session_ready, got {ready.get('type')!r}")
        self._vla_send(ws, msgpack, {"type": "instruction",
                                     "session_id": session_id,
                                     "text": instruction, "frame_id": 0})

        jpegs = [self._frame_jpeg(f, Image, view_state)[0] for f in frames]
        jpegs = jpegs[-_DEXTER_OBS_FRAMES:]
        while len(jpegs) < _DEXTER_OBS_FRAMES:
            jpegs.append(jpegs[-1])
        if info is not None:
            info["obs_count"] = len(jpegs)
        _log_provider_event(
            "dexter_session_begin",
            {"session_id": session_id,
             "endpoint": _safe_log_endpoint(self.url, self._key),
             "protocol_version": DEXTER_PROTOCOL_VERSION,
             "view_key": info.get("view_key") if info is not None else None,
             "obs_count": len(jpegs)},
            component="provider.dexter")
        with self._lock:
            nx, ny = self._cursor_norm
        state = [float(nx), float(ny), 0.0, 0.0, 0.0]
        actions_msg = None
        # Replay the frame stream first, then ask for a prediction on
        # the newest frame. Requesting on every obs (as this used to)
        # makes the server start a model call on the OLDEST frame in
        # the stream; a multi-step task then grounds its clicks
        # against the previous page. Only the last obs carries
        # request=True, so the server's history window has the stream
        # and the returned action refers to the current frame.
        last_i = len(jpegs) - 1
        for i, jpeg in enumerate(jpegs):
            self._vla_send(ws, msgpack, {
                "type": "obs", "session_id": session_id, "frame": jpeg,
                "state": state, "frame_id": i, "t": i / 30.0,
                "request": i == last_i})
            while actions_msg is None:
                msg = self._vla_recv(ws, msgpack)
                if msg.get("type") == "actions":
                    actions_msg = msg
                    break
                if (msg.get("type") == "obs_ack"
                        and msg.get("frame_id") == i):
                    break
            if actions_msg is not None:
                break
        while actions_msg is None:
            msg = self._vla_recv(ws, msgpack)
            if msg.get("type") == "actions":
                actions_msg = msg
        rows = actions_msg.get("rows") or []
        if rows:
            try:
                value = (
                    min(max(float(rows[-1][0]), 0.0), 1.0),
                    min(max(float(rows[-1][1]), 0.0), 1.0))
                with self._lock:
                    if self._closed:
                        raise ProviderError("dexter provider is closed")
                    self._cursor_norm = value
            except ProviderError:
                raise
            except Exception:
                pass
        status = str(actions_msg.get("step_status") or "").lower()
        if info is not None:
            info["rows"] = [list(row) for row in rows[-64:]]
            info["step_status"] = status
            info["inference_ms"] = actions_msg.get("inference_ms")
        acts = dexter_rows_to_actions(
            rows, view_state["mapping"], fw, fh, self.name)
        self._vla_send(ws, msgpack, {"type": "session_end",
                                     "session_id": session_id})
        ended = self._vla_recv(ws, msgpack)
        if ended.get("type") != "session_ended":
            raise ProviderError(
                f"expected session_ended from dexter server, got "
                f"{ended.get('type')!r}")
        ended_sid = ended.get("session_id")
        if ended_sid is not None and ended_sid != session_id:
            raise ProviderError(
                "dexter server ended the wrong session "
                f"(expected {session_id!r}, got {ended_sid!r})")
        return acts, status

    def _vla_plan(self, instruction: str, frames: list[Frame], *, info=None):
        """Plan through the vla_protocol transport.  One idle connection is
        reused sequentially (config/view/warmup kept); a concurrent call leases
        its own fresh socket.  Retries once fresh if a reused connection went
        stale; any failure/abandonment closes only this call's local socket."""
        self._ensure_open()
        _validate_dexter_endpoint(self.url)
        msgpack, Image = self._dexter_imports()
        fw, fh = self._frame_size(frames[-1], Image)
        for attempt in range(2):
            conn, reused = self._lease_conn(Image, frames, fw, fh, msgpack)
            if info is not None:
                info["attempts"] = attempt + 1
                info["reused_connection"] = reused
            try:
                result = self._vla_plan_attempt(
                    conn, instruction, frames, Image, msgpack, fw, fh,
                    info=info)
            except BaseException as exc:
                self._release_conn(conn, ok=False)
                if isinstance(exc, ProviderError) and reused and attempt == 0:
                    _log_provider_event(
                        "dexter_reconnect_retry",
                        {"endpoint": _safe_log_endpoint(self.url, self._key),
                         "attempt": attempt + 1,
                         "reason": "reused connection failed",
                         "error": _redact_error(
                             exc, extra=(self._key or "",))},
                        level=logging.WARNING,
                        component="provider.dexter")
                    continue
                raise
            else:
                self._release_conn(conn, ok=True)
                return result
        raise ProviderError("dexter plan failed after reconnect")  # pragma: no cover

    def _command_transport(self, instruction: str, png: bytes,
                           prev_png=_UNSET) -> dict:
        """Bridge to a real Dexter client process (OPENSKYDIVE_DEXTER_CMD):
        JSON {instruction, frame_png_b64, prev_frame_png_b64} on stdin,
        JSON {gestures|actions, status} on stdout. This is how the
        Steelman client/MCP is attached without bundling their code.

        ``prev_png`` is passed explicitly by the internal plan path so
        concurrent calls never swap shared previous-frame buffers; the
        fallback read keeps direct external calls working."""
        import shlex
        import subprocess
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        error_for_log = None
        parsed_response = None
        returncode = None
        try:
            argv = shlex.split(os.environ["OPENSKYDIVE_DEXTER_CMD"])
            if prev_png is _UNSET:
                with self._lock:
                    prev_png = self._prev_png
            payload = {
                "instruction": instruction,
                "frame_png_b64": base64.b64encode(png).decode(),
                "prev_frame_png_b64": (base64.b64encode(prev_png).decode()
                                       if prev_png else None),
            }
            r = subprocess.run(
                argv, input=json.dumps(payload), capture_output=True,
                text=True, timeout=self.timeout or 60)
            returncode = r.returncode
            if r.returncode != 0:
                raise ProviderError(
                    f"dexter command failed ({r.returncode}): "
                    f"{_redact_error((r.stderr or '').strip())[:200]}")
            try:
                parsed_response = json.loads(r.stdout)
                return parsed_response
            except Exception as exc:
                raise ProviderError(
                    f"dexter command returned non-JSON: {_redact_error(exc)}"
                ) from exc
        except BaseException as exc:
            error_for_log = _redact_error(exc, extra=(self._key or "",))
            raise
        finally:
            if active:
                try:
                    _log_provider_event(
                        "dexter_command_transport",
                        {
                            "request": {
                                "instruction": instruction,
                                "frame_bytes": len(png),
                                "has_prev_frame": bool(prev_png),
                                "prev_frame_bytes": (len(prev_png)
                                                     if prev_png else 0),
                            },
                            "response": _strip_media_fields(parsed_response),
                            "returncode": returncode,
                            "duration_ms": (
                                time.perf_counter() - start) * 1000.0,
                            "status": ("error" if error_for_log is not None
                                       else "ok"),
                            "error": error_for_log,
                        },
                        component="provider.dexter")
                except Exception:
                    pass

    # -- real vla_protocol transport (default) -------------------------

    def _dexter_imports(self):
        try:
            import msgpack
        except ImportError as exc:
            raise ProviderError(
                f"Dexter backend needs 'msgpack': {_DEXTER_DEPS_HINT}. "
                "See docs/DEXTER.md.") from exc
        try:
            from PIL import Image
        except ImportError as exc:
            raise ProviderError(
                f"Dexter backend needs Pillow: {_DEXTER_DEPS_HINT}. "
                "See docs/DEXTER.md.") from exc
        return msgpack, Image

    def _connect(self):
        _validate_dexter_endpoint(self.url)
        if self._ws_connect is not None:
            try:
                return self._ws_connect(self.url)
            except TypeError:
                return self._ws_connect(self.url, timeout=self.timeout)
        try:
            ws_client = _dexter_ws_connect()
        except ImportError as exc:
            try:
                import websockets
                have = getattr(websockets, "__version__", "?")
                detail = (f"installed websockets {have} is too old "
                          "(sync client needs >=16)" if have != "?"
                          else "websockets sync client unavailable")
            except ImportError:
                detail = "websockets is not installed"
            raise ProviderError(
                f"Dexter backend needs the websockets sync client ({detail}): "
                f"{_DEXTER_DEPS_HINT}. See docs/DEXTER.md.") from exc
        try:
            if self._key:
                return ws_client.connect(
                    self.url, compression=None, open_timeout=self.timeout,
                    additional_headers={"Authorization": f"Bearer {self._key}"})
            return ws_client.connect(self.url, compression=None,
                                     open_timeout=self.timeout)
        except Exception as exc:
            raise ProviderError(
                f"dexter server unreachable at {_redact_error(self.url)} ({_redact_error(exc)}); start it "
                "per docs/DEXTER.md. Note: another application may be "
                "holding this port — pick a free one with "
                "OPENSKYDIVE_DEXTER_WS_URL=ws://127.0.0.1:<port>/ws") from exc

    def _vla_send(self, ws, msgpack, payload: dict) -> None:
        try:
            ws.send(msgpack.packb(payload))
        except Exception as exc:
            raise ProviderError(
                f"dexter server connection failed while sending "
                f"{payload.get('type')}: {_redact_error(exc)}") from exc

    def _vla_recv(self, ws, msgpack) -> dict:
        try:
            data = ws.recv(timeout=self.timeout)
        except TimeoutError as exc:
            raise ProviderError(
                f"timed out after {self.timeout:g}s waiting for the dexter "
                f"server at {_redact_error(self.url)} (CPU inference is slow: raise "
                "OPENSKYDIVE_PROVIDER_TIMEOUT)") from exc
        except Exception as exc:
            code = getattr(getattr(exc, "rcvd", None), "code", None)
            verdict = dexter_probe_verdict(code)
            extra = {"busy": " (server busy: another client is connected)",
                     "key-refused": " (set OPENSKYDIVE_DEXTER_KEY)"}.get(verdict, "")
            raise ProviderError(
                f"dexter server at {_redact_error(self.url)} closed the connection "
                f"(code={code}){extra}: {_redact_error(exc)}") from exc
        if isinstance(data, str):
            raise ProviderError(
                f"dexter server at {_redact_error(self.url)} sent text, expected binary "
                "vla_protocol — is a Dexter-1 server really on this port?")
        try:
            msg = msgpack.unpackb(data, raw=False)
        except Exception as exc:
            raise ProviderError(
                f"dexter server at {_redact_error(self.url)} sent non-msgpack data "
                f"({_redact_error(exc)}); "
                "is a Dexter-1 server really on this port?") from exc
        if not isinstance(msg, dict) or "type" not in msg:
            raise ProviderError(f"dexter server sent a malformed message: {_redact_error(repr(msg))}")
        return msg

    @staticmethod
    def _frame_image(frame: Frame, Image):
        if frame.pixels is not None and frame.width and frame.height:
            return Image.frombytes("RGB", (frame.width, frame.height), frame.pixels)
        if frame.encoded:
            import io
            with Image.open(io.BytesIO(frame.encoded)) as img:
                return img.convert("RGB")
        raise ProviderError(
            "dexter backend needs a frame with pixels or encoded image data")

    def _is_command_bridge(self) -> bool:
        if getattr(self, "_command_bridge", False):
            return True
        transport = self.transport
        if transport is None:
            return False
        return (getattr(transport, "__func__", None)
                is DexterProvider._command_transport)

    def _transport_request(self, instruction, png, prev_png=_UNSET):
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        error_for_log = None
        acts = None
        status = ""
        gestures = []
        try:
            try:
                if prev_png is _UNSET:
                    resp = self.transport(instruction, png)
                else:
                    resp = self._command_transport(instruction, png, prev_png)
                gestures = resp.get("gestures") or resp.get("actions") or []
                acts = gestures_to_actions(gestures, self.name)
                status = str(resp.get("status", "")).lower()
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(
                    f"dexter request failed: {_redact_error(exc)}") from exc
            return acts, status
        except BaseException as exc:
            error_for_log = _redact_error(exc, extra=(self._key or "",))
            raise
        finally:
            if active:
                try:
                    _log_provider_event(
                        "dexter_transport_request",
                        {
                            "request": {
                                "instruction": instruction,
                                "frame_bytes": len(png),
                                "has_prev_frame": (prev_png is not _UNSET
                                                   and bool(prev_png)),
                            },
                            "response": {
                                "actions": _actions_log(acts or []),
                                "gestures": gestures,
                                "status": status,
                            },
                            "duration_ms": (
                                time.perf_counter() - start) * 1000.0,
                            "status": ("error" if error_for_log is not None
                                       else "ok"),
                            "error": error_for_log,
                        },
                        component="provider.dexter")
                except Exception:
                    pass

    def _plan_with_frames(self, instruction: str, frame: Frame,
                          frames: list[Frame], history: list[str]) -> list[Action]:
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        call_id = _logging_utils.new_call_id() if active else None
        info: dict = {}
        call_frames = list(frames) if frames else [frame]
        transport_mode = "vla_protocol"
        if self.transport is not None:
            transport_mode = ("command_bridge" if self._is_command_bridge()
                              else "legacy_transport")
        error_for_log = None
        result_actions: list[Action] = []
        try:
            result_actions = self._plan_with_frames_impl(
                instruction, frame, frames, history, info=info)
            return result_actions
        except BaseException as exc:
            error_for_log = _redact_error(
                exc, extra=(self._key or "", self.url))
            raise
        finally:
            if active:
                try:
                    request_log = {
                        "instruction": instruction,
                        "history": list(history)[-10:],
                        "frame_count": len(call_frames),
                        "frames": [_frame_meta(f) for f in call_frames],
                        "protocol": transport_mode,
                        "protocol_version": DEXTER_PROTOCOL_VERSION,
                        "model": self.server_model,
                    }
                    for key in ("view_key", "obs_count", "session_id"):
                        if info.get(key) is not None:
                            request_log[key] = info.get(key)
                    final_status = (info.get("final_status")
                                    or info.get("step_status") or "")
                    response_log = {
                        "actions": _actions_log(result_actions),
                        "status": final_status or None,
                        "step_status": (info.get("step_status")
                                        or final_status or None),
                        "complete": final_status == "complete",
                        "impossible": final_status == "impossible",
                        "attempts": info.get("attempts"),
                        "reused_connection": info.get("reused_connection"),
                        "server_model": self.server_model,
                        "already_reported_done": info.get("already_done",
                                                           False),
                        "inference_ms": info.get("inference_ms"),
                    }
                    if info.get("rows") is not None:
                        response_log["rows"] = info.get("rows")
                    _logging_utils.log_model_call(
                        "provider.dexter",
                        model=self.server_model or "dexter-1-0.8b",
                        backend="dexter",
                        endpoint=_safe_log_endpoint(self.url, self._key),
                        request=request_log,
                        response=response_log,
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "protocol": transport_mode,
                            "protocol_version": DEXTER_PROTOCOL_VERSION,
                            "server_model": self.server_model,
                            "timeout": self.timeout,
                            "transport": ("injected"
                                          if self.transport is not None
                                          else "vla_protocol"),
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass

    def _plan_with_frames_impl(self, instruction: str, frame: Frame,
                               frames: list[Frame], history: list[str],
                               *, info=None) -> list[Action]:
        """Run one plan with explicit per-call frames.

        ``plan_stream`` hands its exact frame list here; ``plan`` passes
        ``[frame]``.  No shared ``_stream_frames`` handoff exists, so
        concurrent streams cannot steal each other's observations and a
        plain ``plan()`` never consumes another call's stream."""
        self._ensure_open()
        call_frames = list(frames) if frames else [frame]
        if self.transport is not None:
            newest = call_frames[-1] if call_frames else frame
            png = frame_png(newest)
            if self._is_command_bridge():
                with self._command_lock:
                    self._ensure_open()
                    if len(call_frames) >= 2:
                        prev_png = frame_png(call_frames[-2])
                    else:
                        with self._lock:
                            if self._closed:
                                raise ProviderError("dexter provider is closed")
                            prev_png = self._prev_png
                    acts, status = self._transport_request(
                        instruction, png, prev_png)
                    with self._lock:
                        if self._closed:
                            raise ProviderError("dexter provider is closed")
                        self._prev_png = png
            else:
                acts, status = self._transport_request(instruction, png)
        else:
            acts, status = self._vla_plan(instruction, call_frames, info=info)
        if info is not None:
            info["step_status"] = status
            info["final_status"] = status
        with self._lock:
            if self._closed:
                raise ProviderError("dexter provider is closed")
            already_done = self._done_instruction == instruction
            if already_done and status in ("complete", "impossible"):
                if info is not None:
                    info["already_done"] = True
                return []
            if status in ("complete", "impossible"):
                self._done_instruction = instruction
        if status == "complete":
            return acts
        if status == "impossible":
            acts.append(Action("overlay_text",
                               {"text": "Dexter reports this task is impossible"},
                               self.name))
        return acts

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        return self._plan_with_frames(instruction, frame, [frame], history)

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Dexter reads a frame stream: pass the whole stream as the
        observation sequence (vla_protocol) or as previous/current PNGs
        (legacy command bridge), all scoped to this call."""
        self._ensure_open()
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        return self._plan_with_frames(
            instruction, frames[-1], list(frames), history)


def _unique_providers(providers):
    seen = set()
    out = []
    for provider in providers:
        if provider is None or id(provider) in seen:
            continue
        seen.add(id(provider))
        out.append(provider)
    return out


def _clear_caches_of(providers) -> None:
    for provider in _unique_providers(providers):
        fn = getattr(provider, "clear_caches", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def _close_providers(providers) -> None:
    for provider in _unique_providers(providers):
        fn = getattr(provider, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def _provider_failure_is_retryable(exc: BaseException) -> bool:
    """Whether a fallback chain may try the next provider for ``exc``.

    Classified ``ProviderError`` values opt in explicitly.  Transient
    transport exceptions are retryable, parse/schema errors are not, and
    unclassified legacy failures keep the historical fallback behavior.
    """
    if isinstance(exc, ProviderError):
        # Plain legacy ProviderError("fixture down") carries no provider/status
        # classification; keep historical fallback behavior for it.  Classified
        # errors from this module always set provider/status and opt in via
        # retryable=True.
        if getattr(exc, "provider", None) is None and getattr(
                exc, "status", None) is None:
            return True
        return bool(getattr(exc, "retryable", False))
    if isinstance(exc, (TimeoutError, ConnectionError,
                        urllib.error.URLError)):
        return True
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return False
    return True


def _named_fallback_error(provider_name: str, exc: BaseException, *,
                          retryable: bool) -> ProviderError:
    """Build a named, redacted ProviderError for a propagated failure."""
    text = _redact_error(exc) or type(exc).__name__
    if provider_name and provider_name not in text:
        text = f"{provider_name}: {text}"
    status = (getattr(exc, "status", None)
              if isinstance(exc, ProviderError) else None)
    provider = (getattr(exc, "provider", None)
                if isinstance(exc, ProviderError) else None)
    return ProviderError(text, provider=provider or provider_name,
                         status=status, retryable=retryable)


class FallbackProvider:
    """Try providers in order; first success wins, failures collected.

    A provider returning [] (planner-done) is a success, not a failure.
    Non-retryable failures (auth, bad request, parse errors) propagate
    immediately without calling later providers.  Every returned action
    still passes the session safety guard."""

    name = "fallback"

    def __init__(self, providers):
        self.providers = list(providers)
        self.errors: list[str] = []
        self._closed = False

    @property
    def execute_chunk(self) -> bool:
        """Any child chunking provider enables chunk mode for the chain."""
        return any(bool(getattr(provider, "execute_chunk", False))
                   for provider in self.providers)

    def clear_caches(self) -> None:
        _clear_caches_of(self.providers)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_providers(self.providers)

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        active = _logging_active()
        errors = []
        for index, provider in enumerate(self.providers):
            pname = getattr(provider, "name", type(provider).__name__)
            start = time.perf_counter() if active else 0.0
            if active:
                _log_provider_event(
                    "fallback_attempt",
                    {"wrapper": "fallback", "provider": pname,
                     "index": index, "mode": "plan",
                     "instruction_chars": len(instruction or ""),
                     "history_count": len(history or [])},
                    component="provider.fallback")
            try:
                acts = provider.plan(instruction, frame, history)
            except Exception as exc:
                retryable = _provider_failure_is_retryable(exc)
                detail = _redact_error(exc)
                status = (getattr(exc, "status", None)
                          if isinstance(exc, ProviderError) else None)
                errors.append(f"{pname}: {detail}")
                if active:
                    _log_provider_event(
                        "fallback_error",
                        {"wrapper": "fallback", "provider": pname,
                         "index": index, "mode": "plan",
                         "error": detail,
                         "error_type": type(exc).__name__,
                         "retryable": retryable, "status": status,
                         "duration_ms": (time.perf_counter() - start) * 1000.0},
                        level=logging.WARNING,
                        component="provider.fallback")
                if not retryable:
                    self.errors = errors
                    if active:
                        _log_provider_event(
                            "fallback_abort",
                            {"wrapper": "fallback", "provider": pname,
                             "index": index, "mode": "plan",
                             "reason": "non_retryable", "error": detail,
                             "status": status},
                            level=logging.ERROR,
                            component="provider.fallback")
                    raise _named_fallback_error(
                        pname, exc, retryable=False) from exc
                if active and index + 1 < len(self.providers):
                    next_provider = self.providers[index + 1]
                    next_name = getattr(next_provider, "name",
                                        type(next_provider).__name__)
                    _log_provider_event(
                        "fallback_switch",
                        {"wrapper": "fallback", "provider": pname,
                         "from": pname, "to": next_name, "index": index,
                         "next_index": index + 1, "mode": "plan",
                         "reason": "retryable_error", "error": detail,
                         "status": status},
                        component="provider.fallback")
                continue
            if active:
                _log_provider_event(
                    "fallback_selected",
                    {"wrapper": "fallback", "provider": pname,
                     "chosen": pname, "index": index, "mode": "plan",
                     "fallback_used": index > 0,
                     "action_count": len(acts or []),
                     "actions": _actions_log(acts or []),
                     "duration_ms": (time.perf_counter() - start) * 1000.0},
                    component="provider.fallback")
            return acts
        self.errors = errors
        if active:
            _log_provider_event(
                "fallback_exhausted",
                {"wrapper": "fallback", "mode": "plan", "errors": errors},
                level=logging.ERROR, component="provider.fallback")
        raise ProviderError(
            "all fallback providers failed: " + "; ".join(errors),
            provider=self.name, retryable=True)

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Stream variant: each provider's plan_stream if it has one,
        else its plan() on the newest frame. First success wins."""
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        active = _logging_active()
        errors = []
        for index, provider in enumerate(self.providers):
            pname = getattr(provider, "name", type(provider).__name__)
            start = time.perf_counter() if active else 0.0
            if active:
                _log_provider_event(
                    "fallback_attempt",
                    {"wrapper": "fallback", "provider": pname,
                     "index": index, "mode": "plan_stream",
                     "instruction_chars": len(instruction or ""),
                     "frame_count": len(frames or []),
                     "history_count": len(history or [])},
                    component="provider.fallback")
            try:
                stream = getattr(provider, "plan_stream", None)
                if stream is not None:
                    acts = stream(instruction, frames, history)
                else:
                    acts = provider.plan(instruction, frames[-1], history)
            except Exception as exc:
                retryable = _provider_failure_is_retryable(exc)
                detail = _redact_error(exc)
                status = (getattr(exc, "status", None)
                          if isinstance(exc, ProviderError) else None)
                errors.append(f"{pname}: {detail}")
                if active:
                    _log_provider_event(
                        "fallback_error",
                        {"wrapper": "fallback", "provider": pname,
                         "index": index, "mode": "plan_stream",
                         "error": detail,
                         "error_type": type(exc).__name__,
                         "retryable": retryable, "status": status,
                         "duration_ms": (time.perf_counter() - start) * 1000.0},
                        level=logging.WARNING,
                        component="provider.fallback")
                if not retryable:
                    self.errors = errors
                    if active:
                        _log_provider_event(
                            "fallback_abort",
                            {"wrapper": "fallback", "provider": pname,
                             "index": index, "mode": "plan_stream",
                             "reason": "non_retryable", "error": detail,
                             "status": status},
                            level=logging.ERROR,
                            component="provider.fallback")
                    raise _named_fallback_error(
                        pname, exc, retryable=False) from exc
                if active and index + 1 < len(self.providers):
                    next_provider = self.providers[index + 1]
                    next_name = getattr(next_provider, "name",
                                        type(next_provider).__name__)
                    _log_provider_event(
                        "fallback_switch",
                        {"wrapper": "fallback", "provider": pname,
                         "from": pname, "to": next_name, "index": index,
                         "next_index": index + 1, "mode": "plan_stream",
                         "reason": "retryable_error", "error": detail,
                         "status": status},
                        component="provider.fallback")
                continue
            if active:
                _log_provider_event(
                    "fallback_selected",
                    {"wrapper": "fallback", "provider": pname,
                     "chosen": pname, "index": index,
                     "mode": "plan_stream",
                     "fallback_used": index > 0,
                     "action_count": len(acts or []),
                     "actions": _actions_log(acts or []),
                     "duration_ms": (time.perf_counter() - start) * 1000.0},
                    component="provider.fallback")
            return acts
        self.errors = errors
        if active:
            _log_provider_event(
                "fallback_exhausted",
                {"wrapper": "fallback", "mode": "plan_stream",
                 "errors": errors},
                level=logging.ERROR, component="provider.fallback")
        raise ProviderError(
            "all fallback providers failed: " + "; ".join(errors),
            provider=self.name, retryable=True)


# Instructions needing semantic planning/typing go to the chat LLM;
# pure grounding (click/move/scroll/double/right) goes to Dexter
# first (~0.65 s/call measured live vs seconds-scale chat calls).
_LLM_RE = re.compile(
    r"\b(type|typing|write|open|launch|circle|annotate|highlight|"
    r"send|delete|press|fill|paste)\b", re.I)


class HybridProvider:
    """Dexter-first realtime routing: Dexter (on-device gesture
    model, ~0.65 s/call) handles click/move/scroll grounding; the
    chat LLM (e.g. deepseek via Go) handles typing, opening,
    annotating and other semantic steps, and backs up Dexter when
    it fails or returns nothing before anything has executed.
    Once actions have executed, an empty result is respected as
    planner-done (no second-guessing mid-task)."""

    name = "hybrid"

    def __init__(self, realtime=None, llm=None):
        self.realtime = realtime
        self.llm = llm
        self.errors: list[str] = []
        self._closed = False

    @property
    def execute_chunk(self) -> bool:
        """Chunk mode if either routed child provider returns chunks."""
        return any(bool(getattr(provider, "execute_chunk", False))
                   for provider in (self.realtime, self.llm)
                   if provider is not None)

    def clear_caches(self) -> None:
        _clear_caches_of((self.realtime, self.llm))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_providers((self.realtime, self.llm))

    def _route(self, instruction):
        text = instruction or ""
        if self.llm is not None and (_LLM_RE.search(text)
                                     or _COORD_INSTRUCTION_RE.search(text)):
            return self.llm, self.realtime
        if self.realtime is not None:
            return self.realtime, self.llm
        return self.llm, None

    @staticmethod
    def _executed_any(history) -> bool:
        return any(str(h) and not str(h).startswith(("user:", "agent:"))
                   for h in history or [])

    def _delegate(self, provider, instruction, frame, frames, history):
        if frames:
            stream = getattr(provider, "plan_stream", None)
            if stream is not None:
                return stream(instruction, frames, history)
            return provider.plan(instruction, frames[-1], history)
        return provider.plan(instruction, frame, history)

    def _plan_routed(self, instruction, frame, frames, history):
        active = _logging_active()
        primary, secondary = self._route(instruction)
        pname = getattr(primary, "name", "primary") if primary is not None else None
        sname = (getattr(secondary, "name", "secondary")
                 if secondary is not None else None)
        if active:
            _log_provider_event(
                "hybrid_route",
                {"wrapper": "hybrid", "primary": pname, "secondary": sname,
                 "chosen": None, "instruction_chars": len(instruction or ""),
                 "frame_count": len(frames or []),
                 "history_count": len(history or []),
                 "executed_any": self._executed_any(history)},
                component="provider.hybrid")
        if primary is None:
            raise ProviderError("hybrid: no provider available")
        errors = []
        start = time.perf_counter() if active else 0.0
        try:
            acts = self._delegate(primary, instruction, frame, frames, history)
        except Exception as exc:
            errors.append(
                f"{getattr(primary, 'name', 'primary')}: {_redact_error(exc)}")
            if active:
                _log_provider_event(
                    "hybrid_error",
                    {"wrapper": "hybrid", "role": "primary",
                     "provider": pname, "error": _redact_error(exc),
                     "duration_ms": (time.perf_counter() - start) * 1000.0},
                    level=logging.WARNING, component="provider.hybrid")
            acts = None
        if acts:
            if active:
                _log_provider_event(
                    "hybrid_selected",
                    {"wrapper": "hybrid", "provider": pname,
                     "chosen": pname, "role": "primary",
                     "fallback_used": False,
                     "action_count": len(acts or []),
                     "actions": _actions_log(acts or []),
                     "duration_ms": (time.perf_counter() - start) * 1000.0},
                    component="provider.hybrid")
            return acts
        # Empty (done/impossible) or failed: fall back only when
        # nothing has executed yet this run.
        if secondary is not None and not self._executed_any(history):
            if active:
                _log_provider_event(
                    "hybrid_fallback",
                    {"wrapper": "hybrid", "from": pname, "to": sname,
                     "chosen": sname,
                     "reason": "primary_failed" if acts is None else
                               "primary_empty",
                     "executed_any": False},
                    component="provider.hybrid")
            sec_start = time.perf_counter() if active else 0.0
            try:
                acts2 = self._delegate(secondary, instruction, frame,
                                       frames, history)
            except Exception as exc:
                errors.append(
                    f"{getattr(secondary, 'name', 'secondary')}: "
                    f"{_redact_error(exc)}")
                if active:
                    _log_provider_event(
                        "hybrid_error",
                        {"wrapper": "hybrid", "role": "secondary",
                         "provider": sname, "error": _redact_error(exc),
                         "duration_ms": (time.perf_counter() - sec_start)
                         * 1000.0},
                        level=logging.WARNING, component="provider.hybrid")
                if acts is None:
                    self.errors = errors
                    if active:
                        _log_provider_event(
                            "hybrid_exhausted",
                            {"wrapper": "hybrid", "errors": errors},
                            level=logging.ERROR, component="provider.hybrid")
                    raise ProviderError(
                        "all hybrid providers failed: " + "; ".join(errors))
                return acts
            if active:
                _log_provider_event(
                    "hybrid_selected",
                    {"wrapper": "hybrid", "provider": sname,
                     "chosen": sname, "role": "secondary",
                     "fallback_used": True,
                     "action_count": len(acts2 or []),
                     "actions": _actions_log(acts2 or []),
                     "duration_ms": (time.perf_counter() - sec_start)
                     * 1000.0},
                    component="provider.hybrid")
            return acts2
        if acts is None:
            self.errors = errors
            if active:
                _log_provider_event(
                    "hybrid_exhausted",
                    {"wrapper": "hybrid", "errors": errors},
                    level=logging.ERROR, component="provider.hybrid")
            raise ProviderError(
                "all hybrid providers failed: " + "; ".join(errors))
        if active:
            _log_provider_event(
                "hybrid_selected",
                {"wrapper": "hybrid", "provider": pname, "chosen": pname,
                 "role": "primary", "fallback_used": False,
                 "fallback_skipped": True,
                 "reason": "primary_empty_after_executed_actions",
                 "action_count": 0, "actions": [],
                 "duration_ms": (time.perf_counter() - start) * 1000.0},
                component="provider.hybrid")
        return acts

    def plan(self, instruction, frame, history):
        return self._plan_routed(instruction, frame, None, history)

    def plan_stream(self, instruction, frames, history):
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        return self._plan_routed(instruction, frames[-1], list(frames), history)


_POINTER_KINDS = {"move", "click", "double_click", "right_click",
                  "drag", "scroll"}

# User-spoken literal screen coordinates ("click at 960,540"): those
# pointer steps must keep the planner's scaled coordinates instead of
# being handed to Dexter (which ignores literal coordinates and
# grounds semantically, often to a different location).
_COORD_INSTRUCTION_RE = re.compile(r"\b\d{1,4}\s*,\s*\d{1,4}\b")


def _pointer_instruction(step: Action, instruction: str) -> str:
    """Render a planned pointer step as a Dexter grounding
    instruction (element descriptions, not literal coordinates —
    Dexter grounds to visible elements)."""
    a = step.args
    target = a.get("target") or a.get("label") or a.get("text") or ""
    verb = {"click": "Click", "double_click": "Double click",
            "right_click": "Right click", "move": "Move the mouse to",
            "drag": "Drag", "scroll": "Scroll"}.get(step.kind, "Click")
    if step.kind == "scroll":
        return f"Scroll {a.get('direction', 'down')}"
    if target:
        return f"{verb} the {target}" if verb in ("Click", "Double click",
                                                  "Right click") \
            else f"{verb} the {target}"
    if "x" in a and "y" in a:
        return f"{verb} at {a['x']},{a['y']}"
    return instruction


class PlannedHybridProvider:
    """Plan-once hybrid (latency-optimized): the chat LLM plans the
    complete ordered task ONCE (plan_task); each pointer step is then
    grounded live by Dexter (~0.65 s/call measured) on the current
    frame, while type/open/annotate/key steps pass through as
    planned. The session still replans per step, but the expensive
    LLM is called once per task instead of once per step. Dexter
    failures fall back to the planned coordinates."""

    name = "planned-hybrid"
    execute_chunk = False  # per-step grounding needs fresh frames

    def __init__(self, realtime=None, llm=None):
        self.realtime = realtime
        self.llm = llm
        self._plan_key: str | None = None
        self._plan: deque = deque()
        self._dexter_pending: deque = deque()
        self._exhausted = False
        self.errors: list[str] = []
        self._closed = False

    def clear_caches(self) -> None:
        _clear_caches_of((self.realtime, self.llm))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_providers((self.realtime, self.llm))

    def _refill(self, instruction, frame, history):
        if self.llm is None or not hasattr(self.llm, "plan_task"):
            return []
        steps = self.llm.plan_task(instruction, frame, list(history))
        self._plan = deque(steps)
        self._plan_key = instruction
        return steps

    def _plan_routed(self, instruction, frame, frames, history):
        active = _logging_active()
        if self._dexter_pending:
            queued = self._dexter_pending.popleft()
            if active:
                _log_provider_event(
                    "planned_pending_action",
                    {"wrapper": "planned-hybrid", "chosen": "dexter-chunk",
                     "action_kind": queued.kind,
                     "pending_remaining": len(self._dexter_pending)},
                    component="provider.planned-hybrid")
            return [queued]
        if self.llm is None:
            if self.realtime is None:
                raise ProviderError("planned-hybrid: no provider available")
            if active:
                pname = getattr(self.realtime, "name", "realtime")
                _log_provider_event(
                    "planned_route",
                    {"wrapper": "planned-hybrid",
                     "chosen": pname, "reason": "llm_unavailable",
                     "primary": pname, "secondary": None,
                     "instruction_chars": len(instruction or "")},
                    component="provider.planned-hybrid")
            return self._delegate(self.realtime, instruction, frame,
                                  frames, history)
        if self._plan_key != instruction:
            self._plan.clear()
            self._dexter_pending.clear()
            self._exhausted = False
            self._plan_key = instruction
        if not self._plan:
            if self._exhausted:
                # Plan finished: report done once, then allow replan.
                self._exhausted = False
                self._plan_key = None
                if active:
                    _log_provider_event(
                        "planned_result",
                        {"wrapper": "planned-hybrid", "chosen": "plan",
                         "action_count": 0, "reason": "plan_exhausted",
                         "planner_step_done": True},
                        component="provider.planned-hybrid")
                return []
            llm_name = getattr(self.llm, "name", "llm")
            plan_start = time.perf_counter() if active else 0.0
            if active:
                _log_provider_event(
                    "planned_plan_start",
                    {"wrapper": "planned-hybrid", "provider": llm_name,
                     "chosen": llm_name,
                     "instruction_chars": len(instruction or ""),
                     "history_count": len(history or []),
                     "frame": _frame_meta(frame)},
                    component="provider.planned-hybrid")
            try:
                self._refill(instruction, frame, history)
            except Exception as exc:
                if active:
                    _log_provider_event(
                        "planned_error",
                        {"wrapper": "planned-hybrid", "provider": llm_name,
                         "phase": "plan_task",
                         "error": _redact_error(exc),
                         "duration_ms": (time.perf_counter() - plan_start)
                         * 1000.0},
                        level=logging.WARNING,
                        component="provider.planned-hybrid")
                raise
            if active:
                steps = list(self._plan)
                _log_provider_event(
                    "planned_plan_result",
                    {"wrapper": "planned-hybrid", "provider": llm_name,
                     "chosen": llm_name, "planned_count": len(steps),
                     "actions": _actions_log(steps),
                     "duration_ms": (time.perf_counter() - plan_start)
                     * 1000.0},
                    component="provider.planned-hybrid")
            if not self._plan:
                self._plan_key = None  # empty plan: next call replans
                if active:
                    _log_provider_event(
                        "planned_result",
                        {"wrapper": "planned-hybrid", "chosen": "plan",
                         "action_count": 0, "reason": "empty_plan",
                         "planner_step_done": True},
                        component="provider.planned-hybrid")
                return []
        step = self._plan.popleft()
        if not self._plan:
            self._exhausted = True
        explicit_coords = (
            "x" in step.args and "y" in step.args
            and bool(_COORD_INSTRUCTION_RE.search(instruction or "")))
        if (step.kind in _POINTER_KINDS and self.realtime is not None
                and not explicit_coords):
            dex_name = getattr(self.realtime, "name", "realtime")
            ground_start = time.perf_counter() if active else 0.0
            if active:
                _log_provider_event(
                    "planned_route",
                    {"wrapper": "planned-hybrid", "chosen": dex_name,
                     "role": "grounding", "primary": dex_name,
                     "secondary": getattr(self.llm, "name", "llm"),
                     "action_kind": step.kind,
                     "remaining_planned": len(self._plan),
                     "instruction_chars": len(instruction or "")},
                    component="provider.planned-hybrid")
            try:
                grounded = self._delegate(
                    self.realtime, _pointer_instruction(step, instruction),
                    frame, frames, history)
            except Exception as exc:
                self.errors.append(
                    f"dexter grounding failed: {_redact_error(exc)}")
                if active:
                    _log_provider_event(
                        "planned_grounding_fallback",
                        {"wrapper": "planned-hybrid", "provider": dex_name,
                         "fallback": "planned_coordinates",
                         "chosen": "planned",
                         "action_kind": step.kind,
                         "error": _redact_error(exc),
                         "duration_ms": (time.perf_counter() - ground_start)
                         * 1000.0},
                        level=logging.WARNING,
                        component="provider.planned-hybrid")
                return [step]  # planned coordinates as fallback
            if grounded:
                # Guard against wild Dexter groundings: when the planned
                # step already carries coordinates and Dexter lands far
                # away from them, trust the planner's scaled coordinates
                # instead (live Gmail bug: planned Compose at 78,131 was
                # grounded onto the search-options icon at 1178,198).
                try:
                    gx = gy = None
                    for ga in grounded:
                        if "x" in ga.args and "y" in ga.args:
                            gx, gy = float(ga.args["x"]), float(ga.args["y"])
                    if (gx is not None and "x" in step.args
                            and "y" in step.args):
                        px, py = float(step.args["x"]), float(step.args["y"])
                        fw = float(getattr(frame, "width", 0) or 0)
                        fh = float(getattr(frame, "height", 0) or 0)
                        threshold = max(150.0, 0.12 * max(fw, fh)) \
                            if (fw or fh) else 200.0
                        dist = ((gx - px) ** 2 + (gy - py) ** 2) ** 0.5
                        if dist > threshold:
                            if active:
                                _log_provider_event(
                                    "planned_grounding_fallback",
                                    {"wrapper": "planned-hybrid",
                                     "provider": dex_name,
                                     "fallback": "planned_coordinates",
                                     "chosen": "planned",
                                     "reason": "dexter_disagrees_with_plan",
                                     "action_kind": step.kind,
                                     "planned": [px, py],
                                     "grounded": [gx, gy],
                                     "distance_px": round(dist, 1),
                                     "threshold_px": round(threshold, 1),
                                     "duration_ms": (
                                         time.perf_counter() - ground_start)
                                     * 1000.0},
                                    level=logging.WARNING,
                                    component="provider.planned-hybrid")
                            return [step]
                except Exception:
                    pass
                # Dexter often grounds a planned click to a motion-only
                # chunk (move, no press). Without a click the session
                # just moves and stops. Keep the grounded position and
                # turn the final move into the planned press there: LLM
                # planned coords are guesses from the downscaled frame
                # (live: planned 220,440 vs actual button 175,528), while
                # Dexter's move lands on the element.
                press_kinds = {"click", "double_click", "right_click"}
                if (step.kind in press_kinds
                        and not any(a.kind in press_kinds
                                    for a in grounded)):
                    moves = [a for a in grounded if a.kind == "move"
                             and "x" in a.args and "y" in a.args]
                    if moves:
                        converted = Action(
                            step.kind,
                            {"x": moves[-1].args["x"],
                             "y": moves[-1].args["y"]},
                            moves[-1].source)
                        if active:
                            _log_provider_event(
                                "planned_grounded",
                                {"wrapper": "planned-hybrid",
                                 "provider": dex_name,
                                 "chosen": dex_name,
                                 "action_count": 1,
                                 "actions": _actions_log([converted]),
                                 "press_converted": True,
                                 "pending_count": len(self._dexter_pending),
                                 "duration_ms": (
                                     time.perf_counter() - ground_start)
                                 * 1000.0},
                                component="provider.planned-hybrid")
                        return [converted]
                    if active:
                        _log_provider_event(
                            "planned_grounding_fallback",
                            {"wrapper": "planned-hybrid",
                             "provider": dex_name,
                             "fallback": "planned_coordinates",
                             "chosen": "planned",
                             "action_kind": step.kind,
                             "reason": "grounded_without_press_move",
                             "duration_ms": (time.perf_counter() - ground_start)
                             * 1000.0},
                            component="provider.planned-hybrid")
                    return [step]
                self._dexter_pending.extend(grounded[1:])
                if active:
                    _log_provider_event(
                        "planned_grounded",
                        {"wrapper": "planned-hybrid", "provider": dex_name,
                         "chosen": dex_name,
                         "action_count": len(grounded),
                         "actions": _actions_log(grounded),
                         "press_converted": False,
                         "pending_count": len(self._dexter_pending),
                         "duration_ms": (time.perf_counter() - ground_start)
                         * 1000.0},
                        component="provider.planned-hybrid")
                return [grounded[0]]
            if active:
                _log_provider_event(
                    "planned_grounding_fallback",
                    {"wrapper": "planned-hybrid", "provider": dex_name,
                     "fallback": "planned_coordinates", "chosen": "planned",
                     "action_kind": step.kind,
                     "reason": "grounder_returned_empty",
                     "duration_ms": (time.perf_counter() - ground_start)
                     * 1000.0},
                    component="provider.planned-hybrid")
        elif active:
            _log_provider_event(
                "planned_step",
                {"wrapper": "planned-hybrid",
                 "provider": getattr(self.llm, "name", "llm"),
                 "chosen": "planned",
                 "reason": ("explicit_coordinates"
                            if explicit_coords else "non_pointer_step"),
                 "action_kind": step.kind,
                 "action": _actions_log([step]),
                 "remaining_planned": len(self._plan)},
                component="provider.planned-hybrid")
        return [step]

    def _delegate(self, provider, instruction, frame, frames, history):
        if frames:
            stream = getattr(provider, "plan_stream", None)
            if stream is not None:
                return stream(instruction, frames, history)
            return provider.plan(instruction, frames[-1], history)
        return provider.plan(instruction, frame, history)

    def plan(self, instruction, frame, history):
        return self._plan_routed(instruction, frame, None, history)

    def plan_stream(self, instruction, frames, history):
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        return self._plan_routed(instruction, frames[-1], list(frames), history)


def _dexter_lifecycle_for(url: str):
    """Lifecycle manager for the locally-managed Dexter service only
    (default port 18765). Custom test/alternate URLs and non-systemd
    servers are left untouched. Non-loopback/invalid/wss URLs never qualify
    for local service management. Returns (manager, port_ready) or None."""
    try:
        parsed = validate_local_provider_url(url, allowed_schemes=("ws",))
        port = parsed.port
        managed_port = int(os.environ.get(
            "OPENSKYDIVE_DEXTER_MANAGED_PORT", "18765"))
        if port != managed_port:
            return None
        from . import server_lifecycle as _sl
        mgr = _sl.get_server_manager()
        if not mgr.available():
            return None
        return mgr, _sl.port_ready
    except Exception:
        return None


_AUTO_DEXTER_PROBE_TIMEOUT = 2.0


def _dexter_deps_available() -> bool:
    """Cheap dependency check for the optional Dexter client stack.

    Used by ``auto`` routing so it can fall back to the chat LLM without
    starting or loading the local Dexter model just to discover missing
    packages."""
    try:
        import msgpack  # noqa: F401
        from PIL import Image  # noqa: F401
        import websockets.sync.client  # noqa: F401
    except Exception:
        return False
    return True


def _probe_dexter_ws(url: str, timeout: float = 5.0) -> str:
    """Real dexter check: complete the vla_protocol config handshake and
    return the served model name. (The old TCP-connect probe passed for
    any process holding the port — e.g. an unrelated app on 8765.) The
    upstream server only listens after the model weights are loaded, so
    a answered handshake also proves SteelmanLabs/Dexter-1-0.8B loaded."""
    _validate_dexter_endpoint(url)
    try:
        import msgpack
        ws_client = _dexter_ws_connect()
    except ImportError as exc:
        raise ProviderError(
            f"Dexter backend needs 'websockets>=16,<17', msgpack and "
            f"Pillow: {_DEXTER_DEPS_HINT}. See docs/DEXTER.md.") from exc
    key = os.environ.get("OPENSKYDIVE_DEXTER_KEY") or None
    ws = None
    try:
        if key:
            ws = ws_client.connect(
                url, compression=None, open_timeout=timeout,
                additional_headers={"Authorization": f"Bearer {key}"})
        else:
            ws = ws_client.connect(url, compression=None,
                                   open_timeout=timeout)
        ws.send(msgpack.packb({
            "type": "config", "protocol_version": DEXTER_PROTOCOL_VERSION,
            "package_version": f"openskydive-{__version__}", "platform": "linux",
            "features": []}))
        data = ws.recv(timeout=timeout)
    except Exception as exc:
        code = getattr(getattr(exc, "rcvd", None), "code", None)
        verdict = dexter_probe_verdict(code)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if verdict == "busy":
            raise ProviderError(
                f"dexter server at {_redact_error(url)} is busy (another client is "
                "connected); only one session holds it at a time") from exc
        if verdict == "key-refused":
            raise ProviderError(
                f"dexter server at {_redact_error(url)} refused the key; set "
                "OPENSKYDIVE_DEXTER_KEY") from exc
        if status:
            raise ProviderError(
                f"something answers HTTP {status} at {_redact_error(url)} but it is "
                "not a Dexter-1 server; pick a free port with "
                "OPENSKYDIVE_DEXTER_WS_URL=ws://127.0.0.1:<port>/ws") from exc
        raise ProviderError(
            f"no Dexter-1 server at {_redact_error(url)} (code={code}: "
            f"{_redact_error(exc)}); start it "
            "per docs/DEXTER.md (a non-Dexter process may be holding this "
            "port) or use --backend fallback/mock") from exc
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
    try:
        msg = msgpack.unpackb(data, raw=False)
    except Exception as exc:
        raise ProviderError(
            f"something at {_redact_error(url)} answered non-msgpack data; it is not a "
            "Dexter-1 server") from exc
    if not isinstance(msg, dict) or msg.get("type") != "server_config":
        raise ProviderError(
            f"something at {_redact_error(url)} answered {_redact_error(repr(msg))}; it is "
            "not a Dexter-1 server (expected a vla_protocol server_config)")
    return str(msg.get("model") or "dexter-1-0.8b")


class RealtimeAudioProvider:
    """Realtime-audio adapter (experimental): sends audio chunks and/or
    text instructions as Realtime-style events through an injectable
    transport and maps function-call responses back to Actions.
    Default transport is a websockets client (needs `websockets`,
    OPENAI_API_KEY and OPENSKYDIVE_REALTIME_URL); tests inject fakes.
    Frame content is ignored (text/audio only) — see SPEC F2."""

    name = "realtime-audio"

    def clear_caches(self) -> None:
        """No-op: no encoded-image cache is retained."""

    def close(self) -> None:
        """No-op: connections are per-call, not persistent."""

    def __init__(self, transport=None, url: str | None = None):
        self.transport = transport
        self.url = url or os.environ.get("OPENSKYDIVE_REALTIME_URL", "")
        _remember_url_secrets(self.url)
        _remember_secret(os.environ.get("OPENAI_API_KEY"))
        try:
            self.timeout = float(os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30"))
        except ValueError:
            self.timeout = 30.0

    def _ws_transport(self, events: list[dict]) -> list[dict]:
        if self.url:
            try:
                validate_realtime_ws_url(self.url)
            except URLPolicyError as exc:
                raise ProviderError(
                    f"realtime-audio endpoint rejected: {_redact_error(exc)}"
                ) from exc
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key or not self.url:
            raise ProviderError(
                "realtime-audio backend needs OPENAI_API_KEY and "
                "OPENSKYDIVE_REALTIME_URL set")
        try:
            import asyncio
            import websockets.sync.client as ws_client
        except ImportError as exc:
            raise ProviderError(
                "realtime-audio backend needs the 'websockets' package "
                "(pip install websockets)") from exc

        async def _call():
            out = []
            with ws_client.connect(
                    self.url, timeout=self.timeout,
                    additional_headers={"Authorization": f"Bearer {key}"}) as ws:
                for ev in events:
                    ws.send(json.dumps(ev))
                while True:
                    data = json.loads(ws.recv(timeout=self.timeout))
                    out.append(data)
                    if data.get("type") == "response.done":
                        break
            return out

        try:
            return asyncio.run(_call())
        except ProviderError:
            raise
        except Exception as exc:
            detail = _redact_error(exc, extra=(key,))
            target = _redact_error(self.url, extra=(key,))
            raise ProviderError(
                f"realtime-audio server unreachable at {target} "
                f"({detail})") from exc

    def _actions_from_events(self, events: list[dict]) -> list[Action]:
        actions = []
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            item = ev.get("item")
            args_text = None
            if isinstance(item, dict) and item.get("type") == "function_call":
                args_text = item.get("arguments")
            elif ev.get("type") == "response.function_call_arguments.done":
                args_text = ev.get("arguments")
            if not args_text:
                continue
            try:
                parsed = json.loads(args_text)
                actions.append(Action.from_dict(parsed, self.name))
            except Exception:
                continue  # malformed function arguments: skip, never guess
        return actions

    def _history_event(self, history) -> dict | None:
        past = [str(h) for h in list(history)[-10:] if str(h)]
        if not past:
            return None
        return {"type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text",
                                      "text": "Previous actions: "
                                      + "; ".join(past)}]}}

    def plan_from_audio(self, chunks, frame, history) -> list[Action]:
        events = [{"type": "input_audio_buffer.append",
                   "audio": base64.b64encode(bytes(c)).decode()}
                  for c in chunks]
        hist = self._history_event(history)
        if hist is not None:
            events.insert(0, hist)
        events.append({"type": "input_audio_buffer.commit"})
        events.append({"type": "response.create",
                       "response": {"modalities": ["text"]}})
        responses = self._request_events(events)
        return self._actions_from_events(responses)

    def _request_events(self, events: list[dict]) -> list[dict]:
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        call_id = _logging_utils.new_call_id() if active else None
        error_for_log = None
        responses = None
        api_key = os.environ.get("OPENAI_API_KEY", "")
        try:
            try:
                responses = (self.transport or self._ws_transport)(events)
                return responses
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(
                    f"realtime-audio request failed: {_redact_error(exc)}"
                ) from exc
        except BaseException as exc:
            error_for_log = _redact_error(exc, extra=(api_key,))
            raise
        finally:
            if active:
                try:
                    actions = (self._actions_from_events(responses)
                               if responses is not None else [])
                    _logging_utils.log_model_call(
                        "provider.realtime-audio",
                        model="realtime-audio",
                        backend="realtime-audio",
                        endpoint=(_safe_log_endpoint(self.url, api_key)
                                  if self.url else "injected"),
                        request={
                            "events": _strip_media_fields(events),
                            "event_count": len(events or []),
                            "event_types": [
                                ev.get("type") if isinstance(ev, dict) else None
                                for ev in (events or [])
                            ],
                        },
                        response={
                            "events": _strip_media_fields(responses),
                            "actions": _actions_log(actions),
                            "action_count": len(actions),
                        },
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "timeout": self.timeout,
                            "transport": ("injected"
                                          if self.transport is not None
                                          else "ws"),
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        events = []
        hist = self._history_event(history)
        if hist is not None:
            events.append(hist)
        events += [{"type": "conversation.item.create",
                   "item": {"type": "message", "role": "user",
                            "content": [{"type": "input_text",
                                           "text": instruction}]}},
                  {"type": "response.create",
                   "response": {"modalities": ["text"]}}]
        responses = self._request_events(events)
        return self._actions_from_events(responses)


_D1_GRID_ROWS = ("top", "middle", "bottom")
_D1_GRID_COLS = ("left", "center", "right")


def _d1_choice_label(answer) -> str | None:
    """Extract a choice label from a d1-omni answer of unknown exact
    shape (tolerant by design, like the other provider parsers):
    plain string, {'choice': label}, {'label': label}, nested
    {'choice': {'label': ...}}, or a bare probabilities mapping."""
    if isinstance(answer, str):
        return answer
    if isinstance(answer, dict):
        for key in ("choice", "label", "value", "answer"):
            v = answer.get(key)
            if isinstance(v, str):
                return v
            if isinstance(v, dict):
                inner = _d1_choice_label(v)
                if inner:
                    return inner
        probs = answer.get("probabilities")
        if isinstance(probs, dict) and probs:
            try:
                return max(probs, key=lambda k: float(probs[k]))
            except Exception:
                return None
    return None


def _d1_answers_root(answers) -> dict:
    root = answers.get("answers", answers) if isinstance(answers, dict) else {}
    return root if isinstance(root, dict) else {}


def _d1_grid_rc(root: dict):
    """(row, col) indices of the region choice, or None."""
    label = _d1_choice_label(root.get("region"))
    if not label:
        return None
    parts = str(label).strip().lower().replace("_", "-").split("-")
    if len(parts) != 2:
        return None
    if parts[0] not in _D1_GRID_ROWS or parts[1] not in _D1_GRID_COLS:
        return None
    return (_D1_GRID_ROWS.index(parts[0]), _D1_GRID_COLS.index(parts[1]))


def _d1_gated(root: dict) -> bool:
    """True when done/present gates say stop (see _actions_from_answers)."""
    done_p = _d1_noul_prob(root.get("done"))
    if done_p is not None and done_p > 0.5:
        return True
    present_p = _d1_noul_prob(root.get("present"))
    return present_p is not None and present_p < 0.5


def _d1_noul_prob(answer) -> float | None:
    """Extract a yes-probability from a noul answer (tolerant shapes)."""
    if isinstance(answer, (int, float)) and not isinstance(answer, bool):
        return float(answer)
    if isinstance(answer, dict):
        for key in ("noul", "probability", "p", "value"):
            v = answer.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
    return None


def _chunks_to_wav(chunks) -> bytes:
    """Join raw audio chunks into WAV bytes for d1-omni: pass through
    if already WAV, else wrap as 16 kHz mono s16le PCM (the format
    d1/llama.cpp audio ingest expects; recorder-dependent chunks are
    assumed to be raw PCM, as with the realtime-audio provider)."""
    raw = b"".join(bytes(c) for c in chunks)
    if raw[:4] == b"RIFF":
        return raw
    import io
    import wave as _wave
    buf = io.BytesIO()
    with _wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(raw)
    return buf.getvalue()


class D1OmniProvider:
    """LiquidAI d1-Omni-2B decision model (quantized GGUF via
    llama.cpp ``/v1/systemone``): text + picture (+ audio clip) in,
    typed answers out, one forward pass per step — no token decoding,
    which is what keeps this backend in Dexter-class milliseconds.

    The screen is discretised into a 3x3 grid ``choice`` question
    (GGUF boxes are not supported yet); the chosen cell's centre
    becomes a click in original frame coordinates. A ``done`` noul
    question returns [] (planner-done) when the model believes the
    action is complete/absent. Frames are sent downscaled
    (``max_width``, default 960) to bound vision tokens/latency —
    the single most important latency knob, capped further server-side
    by llama.cpp's ``-ub``. Serve quantized per ``docs/D1-OMNI.md``;
    set ``OPENSKYDIVE_D1_URL`` for a non-default endpoint. Mistakes
    are expected (grid clicks, ~1/3-screen precision): this backend
    trades accuracy for a native-audio, millisecond decision loop.
    Criteria/question text is kept short on purpose: long prompts
    push the one-batch input over llama.cpp's physical batch
    (``-ub``) and fail server-side.
    """

    name = "d1-omni"

    def clear_caches(self) -> None:
        """No-op: frames are downscaled per call, not cached."""

    def close(self) -> None:
        """No-op: connections are per-call, not persistent."""

    def __init__(self, url: str | None = None, transport=None,
                 timeout: float | None = None, max_width: int = 960,
                 zoom: bool | None = None):
        # zoom: two-stage grounding — after the coarse 3x3 choice, a
        # second pass over the cropped cell's own 3x3 sub-grid
        # refines the click to ~1/9 screen (costs one extra pass,
        # ~0.35s total warm). Opt-in; env OPENSKYDIVE_D1_ZOOM=1.
        if zoom is None:
            zoom = os.environ.get("OPENSKYDIVE_D1_ZOOM") == "1"
        self.zoom = bool(zoom)
        self.url = url or os.environ.get(
            "OPENSKYDIVE_D1_URL", "http://127.0.0.1:18080/v1/systemone")
        if timeout is None:
            try:
                timeout = float(os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30"))
            except ValueError:
                timeout = 30.0
        self.timeout = timeout
        self.transport = transport
        self.max_width = int(max_width)
        _remember_url_secrets(self.url)

    def _request_payload(self, payload: dict, phase: str):
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        call_id = _logging_utils.new_call_id() if active else None
        error_for_log = None
        response = None
        try:
            response = (self.transport or self._http_transport)(payload)
            return response
        except BaseException as exc:
            error_for_log = _redact_error(exc)
            raise
        finally:
            if active:
                try:
                    _logging_utils.log_model_call(
                        "provider.d1-omni",
                        model="d1-omni-2b",
                        backend="d1-omni",
                        endpoint=_safe_log_endpoint(self.url),
                        request=payload,
                        response=response,
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "phase": phase,
                            "zoom": self.zoom,
                            "max_width": self.max_width,
                            "timeout": self.timeout,
                            "transport": ("injected"
                                          if self.transport is not None
                                          else "http"),
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass

    def _http_transport(self, payload: dict) -> dict:
        try:
            validate_local_provider_url(
                self.url, allowed_schemes=("http", "https"))
        except URLPolicyError as exc:
            raise ProviderError(
                f"d1-omni endpoint rejected: {_redact_error(exc)}"
            ) from exc
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
        except Exception as exc:
            raise ProviderError(
                f"d1-omni server unreachable at {_redact_error(self.url)} "
                f"({_redact_error(exc)}); "
                "serve the quantized GGUF per docs/D1-OMNI.md, e.g. "
                "llama-server -m model-Paretrix-Compact-33pc.gguf "
                "--mmproj mmproj-Paretrix-Balanced.gguf --port 18080") from exc
        try:
            return json.loads(body)
        except Exception as exc:
            raise ProviderError(f"d1-omni reply is not JSON: {_redact_error(exc)}") from exc

    def _ask(self, instruction: str, frame: Frame | None,
             history: list[str], audio_wav: bytes | None = None) -> list[Action]:
        scale = 1.0
        sent_w = sent_h = 0
        criteria: dict[str, str] = {}
        images = None
        if frame is not None:
            png, scale = _downscaled_png(frame, self.max_width)
            sent_w = max(3, int(round(frame.width / scale))) if frame.width else 960
            sent_h = max(3, int(round(frame.height / scale))) if frame.height else 540
            for r, row in enumerate(_D1_GRID_ROWS):
                for c, col in enumerate(_D1_GRID_COLS):
                    criteria[f"{row}-{col}"] = f"{row} row, {col} column"
            images = [f"data:image/png;base64,{base64.b64encode(png).decode()}"]
        state = instruction
        # Only executed actions are "already done"; conversation
        # renderings ("user: <instruction>", "agent: ...") are passed
        # in the shared history by AgentSession but must NOT be folded
        # into the state. Live D1 bug: the first step included
        # "Already done previously: user: Click the D1 Target button",
        # pushing the done gate high so the model returned [] and the
        # session stopped before clicking anything.
        done = [str(h) for h in history or []
                if str(h) and not str(h).startswith(("user:", "agent:"))]
        if done:
            state += "\nAlready done previously: " + "; ".join(done[-5:])
        if audio_wav is not None and not instruction:
            state = ("The user gave a spoken instruction (attached audio). "
                     "Act on what they asked for.")
        payload: dict = {
            "state": state,
            "questions": {
                "region": {
                    "type": "choice",
                    "instructions": (
                        "In which cell of a 3x3 grid is the element needed "
                        "for the spoken instruction in the attached audio?"
                        if audio_wav is not None else
                        f"for this instruction: \"{instruction}\"?"),
                    "criteria": criteria,
                },
                "done": {
                    "type": "noul",
                    "instructions": (
                        "Is the requested action already complete or the "
                        "needed element absent?"),
                },
                "present": {
                    "type": "noul",
                    "instructions": (
                        "Is the element needed for this instruction "
                        "visible in the screenshot?"),
                },
            },
        }
        if images is not None:
            payload["images"] = images
        if audio_wav is not None:
            payload["files"] = [
                f"data:audio/wav;base64,{base64.b64encode(audio_wav).decode()}"]
        try:
            answers = self._request_payload(payload, "coarse")
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"d1-omni request failed: {_redact_error(exc)}") from exc
        if self.zoom and frame is not None and images is not None:
            refined = self._zoom_refine(
                answers, payload, png, frame, scale)
            if refined is not None:
                return refined
        return self._actions_from_answers(answers, frame, sent_w, sent_h, scale)

    def _zoom_refine(self, answers, payload: dict, png: bytes,
                     frame: Frame, scale: float) -> list[Action] | None:
        """Second pass over the cropped coarse cell: the model
        picks a 3x3 sub-cell inside the crop; map it back to the
        coarse cell's sub-region. Any failure/gate -> None (caller
        falls back to the coarse click). Audio is not re-sent:
        the target region is already decided."""
        root = _d1_answers_root(answers)
        if _d1_gated(root):
            return None
        rc = _d1_grid_rc(root)
        if rc is None:
            return None
        r, c = rc
        try:
            import io as _io
            from PIL import Image
            with Image.open(_io.BytesIO(png)) as img:
                w, h = img.size
                x0, x1 = c * w // 3, (c + 1) * w // 3
                y0, y1 = r * h // 3, (r + 1) * h // 3
                crop = img.crop((x0, y0, x1, y1))
                buf = _io.BytesIO()
                crop.save(buf, format="PNG")
                crop_png = buf.getvalue()
        except Exception:
            return None
        import copy as _copy
        payload2 = _copy.deepcopy(payload)
        payload2.pop("files", None)
        payload2["images"] = [
            f"data:image/png;base64,{base64.b64encode(crop_png).decode()}"]
        payload2["questions"]["region"]["instructions"] = (
            "In which cell of a 3x3 grid of the shown crop is the "
            "needed element?")
        try:
            answers2 = self._request_payload(payload2, "zoom")
        except Exception:
            return None
        root2 = _d1_answers_root(answers2)
        if _d1_gated(root2):
            return None
        rc2 = _d1_grid_rc(root2)
        if rc2 is None:
            return None
        sr, sc = rc2
        cell_w, cell_h = x1 - x0, y1 - y0
        cx_sent = x0 + (sc * cell_w // 3 + (sc + 1) * cell_w // 3) // 2
        cy_sent = y0 + (sr * cell_h // 3 + (sr + 1) * cell_h // 3) // 2
        cx = int(round(cx_sent * scale))
        cy = int(round(cy_sent * scale))
        if frame.width:
            cx = min(max(cx, 0), frame.width - 1)
        if frame.height:
            cy = min(max(cy, 0), frame.height - 1)
        return [Action("click", {"x": cx, "y": cy}, self.name)]

    def _actions_from_answers(self, answers, frame: Frame | None,
                              sent_w: int, sent_h: int,
                              scale: float) -> list[Action]:
        root = _d1_answers_root(answers)
        # Measured on the live quantized server: the composite `done`
        # question alone is unreliable for a consumed/absent target,
        # while `present` detects absence cleanly (0.10 vs ~0.9 when
        # visible) — gate on it too so the loop actually stops.
        if _d1_gated(root):
            return []
        rc = _d1_grid_rc(root)
        if rc is None or frame is None or not sent_w or not sent_h:
            cx, cy = _centre(frame) if frame is not None else (640, 400)
            return [Action("click", {"x": cx, "y": cy}, self.name)]
        r, c = rc
        cx_sent = (c * sent_w // 3 + (c + 1) * sent_w // 3) // 2
        cy_sent = (r * sent_h // 3 + (r + 1) * sent_h // 3) // 2
        cx = int(round(cx_sent * scale))
        cy = int(round(cy_sent * scale))
        if frame.width:
            cx = min(max(cx, 0), frame.width - 1)
        if frame.height:
            cy = min(max(cy, 0), frame.height - 1)
        return [Action("click", {"x": cx, "y": cy}, self.name)]

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        return self._ask(instruction, frame, history)

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Latest-frame-wins: one forward pass on the newest frame
        keeps the decision in millisecond class (extra frames cost
        vision tokens linearly for no measured gain at this size)."""
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        return self.plan(instruction, frames[-1], history)

    def plan_from_audio(self, chunks, frame, history) -> list[Action]:
        """Spoken instruction + current frame in one d1 pass: the
        audio clip rides along as a file, the region question stays
        textual — native audio ingest without a separate STT hop."""
        return self._ask("", frame, list(history), audio_wav=_chunks_to_wav(chunks))


def resolve_provider(kind: str):
    """Return (provider, notice). 'auto' prefers a configured API provider."""
    kind = (kind or "auto").lower()
    if kind == "mock":
        return MockProvider(), "mock provider (offline, deterministic)"
    if kind == "dexter":
        provider = DexterProvider()
        if provider.transport is None:  # vla_protocol ws: real handshake probe
            life = _dexter_lifecycle_for(provider.url)
            if life is not None:
                mgr, port_ready = life
                try:
                    try:
                        load_timeout = float(os.environ.get(
                            "OPENSKYDIVE_DEXTER_LOAD_TIMEOUT", "30"))
                    except Exception:
                        load_timeout = 30.0
                    mgr.ensure_loaded(
                        ready=lambda: port_ready(provider.url),
                        timeout_s=max(1.0, load_timeout))
                    mgr.start_monitor()
                except Exception:
                    pass
            model = _probe_dexter_ws(provider.url)
            provider.server_model = model
            return provider, (f"dexter provider ({redact(provider.url)}, "
                              f"model={model})")
        return provider, (f"dexter provider ({redact(provider.url)} via "
                          "OPENSKYDIVE_DEXTER_CMD)")
    if kind == "hybrid":
        realtime = None
        notes = []
        try:
            dex, note = resolve_provider("dexter")
            realtime = dex
            notes.append(note)
        except Exception as exc:
            notes.append(f"dexter unavailable ({_redact_error(exc)})")
        llm = None
        if os.environ.get("OPENAI_API_KEY"):
            try:
                llm = OpenAICompatibleProvider.from_env()
                notes.append("chat LLM (OPENAI_API_KEY set)")
            except ProviderError as exc:
                notes.append(f"chat LLM unavailable ({_redact_error(exc)})")
        if realtime is None and llm is None:
            raise ProviderError(
                "hybrid needs a Dexter server (OPENSKYDIVE_DEXTER_WS_URL) "
                f"and/or OPENAI_API_KEY; not available: {'; '.join(notes)}")
        return (HybridProvider(realtime, llm),
                "hybrid provider (dexter-first): " + "; ".join(notes))
    if kind == "planned":
        realtime = None
        notes = []
        try:
            dex, note = resolve_provider("dexter")
            realtime = dex
            notes.append(note)
        except Exception as exc:
            notes.append(f"dexter unavailable ({_redact_error(exc)})")
        llm = None
        if os.environ.get("OPENAI_API_KEY"):
            try:
                llm = OpenAICompatibleProvider.from_env()
                notes.append("chat LLM planner (OPENAI_API_KEY set)")
            except ProviderError as exc:
                notes.append(f"chat LLM unavailable ({_redact_error(exc)})")
        if realtime is None and llm is None:
            raise ProviderError(
                "planned hybrid needs a Dexter server "
                f"(OPENSKYDIVE_DEXTER_WS_URL) and/or OPENAI_API_KEY; "
                f"not available: {'; '.join(notes)}")
        return (PlannedHybridProvider(realtime, llm),
                "planned-hybrid provider (LLM plans once, Dexter grounds): "
                + "; ".join(notes))
    if kind == "openai-compatible":
        return OpenAICompatibleProvider.from_env(), "OpenAI-compatible provider (user-supplied key)"
    if kind == "realtime-audio":
        return (RealtimeAudioProvider(),
                "realtime-audio provider (experimental; needs API key + websockets)")
    if kind == "d1-omni":
        provider = D1OmniProvider()
        return provider, (f"d1-omni provider (quantized GGUF via llama.cpp "
                          f"/v1/systemone at {redact(provider.url)}; "
                          "see docs/D1-OMNI.md)")
    if kind == "fallback":
        chain = []
        if os.environ.get("OPENAI_API_KEY"):
            chain.append(OpenAICompatibleProvider.from_env())
        if (os.environ.get("OPENSKYDIVE_DEXTER_WS_URL")
                or os.environ.get("OPENSKYDIVE_DEXTER_CMD")):
            chain.append(DexterProvider())
        if os.environ.get("OPENSKYDIVE_D1_URL"):
            chain.append(D1OmniProvider())
        chain.append(MockProvider())
        return (FallbackProvider(chain),
                "fallback chain: " + " -> ".join(p.name for p in chain))
    if kind == "auto":
        ws_url = (os.environ.get("OPENSKYDIVE_DEXTER_WS_URL") or "").strip()
        has_llm_key = bool((os.environ.get("OPENAI_API_KEY") or "").strip())
        if has_llm_key and ws_url:
            llm = OpenAICompatibleProvider.from_env()
            try:
                _validate_dexter_endpoint(ws_url)
                if not _dexter_deps_available():
                    raise ProviderError(
                        "Dexter optional dependencies are missing: "
                        f"{_DEXTER_DEPS_HINT}")
                # Bounded handshake probe only: never run the local
                # lifecycle manager here (that would start/load the
                # Dexter model merely to choose a provider).
                model = _probe_dexter_ws(
                    ws_url, timeout=_AUTO_DEXTER_PROBE_TIMEOUT)
                dex = DexterProvider(url=ws_url)
                dex.server_model = model
                return (
                    PlannedHybridProvider(dex, llm),
                    "planned-hybrid provider (auto: OPENAI_API_KEY + "
                    "OPENSKYDIVE_DEXTER_WS_URL set; LLM plans once, "
                    f"Dexter grounds; dexter provider ({redact(ws_url)}, "
                    f"model={model}); llm model={llm.model})")
            except Exception as exc:
                return (
                    llm,
                    "OpenAI-compatible provider (auto: OPENAI_API_KEY set; "
                    "planned-hybrid unavailable: "
                    f"{_redact_error(exc)}; using LLM-only)")
        if has_llm_key:
            return (OpenAICompatibleProvider.from_env(),
                    "OpenAI-compatible provider (OPENAI_API_KEY set)")
        if ws_url:
            provider = DexterProvider(url=ws_url)
            _validate_dexter_endpoint(provider.url)
            return (
                provider,
                "dexter provider (OPENSKYDIVE_DEXTER_WS_URL set; WARNING: "
                "pointer/grounding-only — cannot plan/open apps/type; set "
                "OPENAI_API_KEY for LLM planning or use --backend "
                "planned/hybrid)")
        return MockProvider(), "mock provider (no OPENAI_API_KEY / Dexter URL set; offline demo mode)"
    raise ProviderError(f"unknown backend: {kind!r}")
