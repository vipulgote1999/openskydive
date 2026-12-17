"""Continuous task-completion verification (inspired by Freefall's
``verify_done`` / ``step_done`` loop).

Planners can claim a task is done even when the screen shows otherwise.  A
:class:`Verifier` gives the session loop an explicit, typed answer to "did
the requested result actually happen?" before accepting that claim.

Two synchronous backends are provided:

- :class:`HeuristicVerifier` is offline and conservative.  It can only look
  at action history / event metadata, *not* at the screenshot, so a positive
  result means "actions ran and the planner reported done", not "the screen
  proves it".  Use it as a cheap fallback or in tests.
- :class:`OpenAICompatibleVerifier` sends the instruction, recent action
  history, optional planner-done context and the latest screenshot to any
  OpenAI-compatible chat completions endpoint and asks for a strict JSON
  verdict.  It does not trust "planner done" on its own.

The session loop is synchronous; ``verify`` is therefore synchronous too.
Only the standard library is required (Pillow is never imported here).
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from . import logging_utils as _logging_utils
from .frames import frame_png
from .redact import redact


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _remember_secret(value) -> None:
    try:
        # Only register realistically long keys globally: short placeholder
        # values like "explicit"/"test-key" used by tests would otherwise
        # redact ordinary log words everywhere (e.g. "explicit stop").
        if isinstance(value, str) and len(value) >= 16:
            _logging_utils.remember_secret(value)
    except Exception:
        pass


def _safe_log_endpoint(url, secret: str = "") -> str:
    try:
        text = str(url)
        text = re.sub(r"(?i)(://)[^/@?#]*@", r"\1[redacted]@", text)
        if "?" in text:
            text = text.split("?", 1)[0] + "?[redacted]"
        if "#" in text:
            text = text.split("#", 1)[0] + "#[redacted]"
        extra = (secret,) if isinstance(secret, str) and len(secret) >= 8 else ()
        return _logging_utils.redact(text, extra)
    except Exception:
        return _logging_utils.redact(str(url))

__all__ = [
    "HeuristicVerifier",
    "EscalatingVerifier",
    "OllayaVerifier",
    "OpenAICompatibleVerifier",
    "VerificationError",
    "VerificationResult",
    "Verifier",
    "parse_verifier_reply",
    "resolve_verifier",
]


class VerificationError(ValueError):
    """A verifier failed to produce a usable, valid verdict."""


@dataclass
class VerificationResult:
    verified: bool
    reason: str = ""
    confidence: float | None = None
    backend: str = ""
    latency_ms: float = 0.0


class Verifier(Protocol):
    """Synchronous task-completion verifier interface."""

    name: str

    def verify(
        self,
        instruction: str,
        frame: Any = None,
        history: list[str] | None = None,
        result_events: list[Any] | None = None,
        attempts: int = 1,
    ) -> VerificationResult:
        ...


# ---------------------------------------------------------------------------
# Offline heuristic verifier

FAILURE_EVENT_KINDS = frozenset(
    {
        "action-failed",
        "blocked",
        "guide-refused",
        "provider-error",
        "deadline",
        "repeat-limit",
        "no-frame",
        # Related failures the session loop also emits.
        "error",
        "provider-timeout",
        "denied-risky",
        "max-steps",
        "usage-limit",
        # A dry-run preview sends no desktop input and is never evidence
        # that the requested task actually completed.
        "dry-run",
    }
)
_ACTION_EVENT_KINDS = frozenset({"executed"})
# Events the LLM verifier should see as preview/failure context rather than
# mistaking them for successful executed actions.
_CONTEXT_EVENT_KINDS = FAILURE_EVENT_KINDS | frozenset(
    {"verify-error", "unverified", "denied"}
)

_FAILURE_HISTORY_RE = re.compile(
    r"\b("
    r"action-failed|blocked|guide-refused|provider-error|deadline|"
    r"repeat-limit|no-frame|failed|failure|error|refused|denied"
    r")\b",
    re.I,
)


def _event_kind(event: Any) -> str:
    if isinstance(event, dict):
        kind = event.get("kind", "")
    else:
        kind = getattr(event, "kind", "")
    return str(kind).strip().lower() if kind is not None else ""


def _event_text(event: Any) -> str:
    if isinstance(event, dict):
        text = event.get("text", "")
    else:
        text = getattr(event, "text", "")
    return str(text).strip() if text is not None else ""


def _event_action(event: Any) -> str:
    if isinstance(event, dict):
        action = event.get("action", "")
    else:
        action = getattr(event, "action", "")
    return str(action).strip() if action is not None else ""


def _failure_reason(event: Any, kind: str) -> str:
    text = _event_text(event)
    return f"{kind}: {text}" if text else kind


class HeuristicVerifier:
    """Conservative offline verifier over event metadata and action history.

    Limitations: this backend never inspects ``frame`` (it cannot see the
    screen).  It can only reject obvious failures and accept when the
    session recorded actions plus an explicit ``planner-done`` event.  A
    positive verdict therefore has modest confidence and does not prove the
    target is visible; use :class:`OpenAICompatibleVerifier` when real
    screen evidence is needed.
    """

    name = "heuristic"

    def verify(
        self,
        instruction: str,
        frame: Any = None,
        history: list[str] | None = None,
        result_events: list[Any] | None = None,
        attempts: int = 1,
    ) -> VerificationResult:
        start = time.perf_counter()

        def done(result: VerificationResult) -> VerificationResult:
            result.latency_ms = (time.perf_counter() - start) * 1000.0
            if _logging_active():
                try:
                    event_kinds = None
                    if result_events is not None:
                        try:
                            event_kinds = [_event_kind(e) for e in result_events]
                        except Exception:
                            event_kinds = None
                    state = {
                        "events_supplied": result_events is not None,
                        "event_kinds": event_kinds,
                        "history_tail": [
                            str(h) for h in list(history or [])[-10:]
                        ],
                        "attempts": attempts,
                        "instruction": instruction,
                        "has_frame": frame is not None,
                    }
                    questions = [{
                        "kind": "completion",
                        "instruction": instruction,
                        "attempts": attempts,
                    }]
                    answers = {
                        "verified": result.verified,
                        "reason": result.reason,
                        "confidence": result.confidence,
                    }
                    _logging_utils.log_decision(
                        "verifier.heuristic",
                        questions=questions,
                        state=state,
                        answers=answers,
                        probability=result.confidence,
                        reason=result.reason,
                        duration_ms=result.latency_ms,
                        backend=self.name,
                        model=None,
                        status="ok",
                        extra={"attempts": attempts},
                    )
                except Exception:
                    pass
            return result

        if result_events is not None:
            # Failures win over planner completion claims, even when the
            # planner emitted ``planner-done`` before the failure.
            for event in result_events:
                kind = _event_kind(event)
                if kind in FAILURE_EVENT_KINDS:
                    return done(
                        VerificationResult(
                            verified=False,
                            reason=_failure_reason(event, kind),
                            confidence=None,
                            backend=self.name,
                        )
                    )

            actions = [e for e in result_events if _event_kind(e) in _ACTION_EVENT_KINDS]
            if not actions:
                return done(
                    VerificationResult(
                        verified=False,
                        reason="no actions executed",
                        confidence=None,
                        backend=self.name,
                    )
                )
            planner_done = any(_event_kind(e) == "planner-done" for e in result_events)
            if planner_done:
                return done(
                    VerificationResult(
                        verified=False,
                        reason=(
                            "planner reported done but completion is not visually "
                            "confirmed; verify every requested outcome is visible"
                        ),
                        confidence=0.25,
                        backend=self.name,
                    )
                )
            return done(
                VerificationResult(
                    verified=False,
                    reason="actions executed but planner did not report done",
                    confidence=None,
                    backend=self.name,
                )
            )

        # Events not supplied: fall back to the last 10 history entries.
        recent = list(history or [])[-10:]
        if not recent:
            return done(
                VerificationResult(
                    verified=False,
                    reason="no actions executed",
                    confidence=None,
                    backend=self.name,
                )
            )
        for entry in recent:
            text = str(entry)
            match = _FAILURE_HISTORY_RE.search(text)
            if match:
                return done(
                    VerificationResult(
                        verified=False,
                        reason=f"failure in action history: {text}",
                        confidence=None,
                        backend=self.name,
                    )
                )
        return done(
            VerificationResult(
                verified=True,
                reason="action history present (no screen evidence)",
                confidence=0.4,
                backend=self.name,
            )
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible chat completions verifier

Transport = Callable[[dict[str, Any]], Any]

_SYSTEM_PROMPT = (
    "You are a strict task-completion verifier. You receive the user's "
    "instruction, the actions executed so far, and the latest screenshot. "
    "Decide whether the instruction's requested final result is actually "
    "achieved and visible on screen. Use the screenshot as evidence of the "
    "outcome; do not trust 'planner done' alone. Merely opening an app, "
    "browser, website or URL does not complete a task that asks to search, "
    "navigate, play or otherwise reach a result: require the final outcome "
    "(for example, the requested video is actually playing, or the requested "
    "content/page state is visible). For tasks that ask to create, edit, "
    "draw, type, write or otherwise modify content, check that the executed "
    "actions actually performed the requested creation/modification; do not "
    "accept merely because a matching diagram, document or content already "
    "exists on screen unless the action history shows the agent created or "
    "changed it (or the task only asked to open/view existing content). "
    "failed actions, blocked/preview events "
    "and dry-run previews are not evidence that the task completed. Honor "
    "explicit positional requirements: if the task names a specific cell, "
    "field, or location (for example cell A1), the requested result must "
    "appear in that location; a matching value elsewhere is not completion. "
    "If the task quotes specific text or names a placeholder/label, that "
    "exact literal text must be visible in the named target; blank or "
    "generic placeholders (for example 'Click to add Title' or 'Click to "
    "add Text') are not completion, and text in another box is not "
    "completion when a specific placeholder was requested. For a save or "
    "export task, the edited content visible with the saved filename/path "
    "shown in the application title bar (or a save confirmation) is "
    "sufficient evidence of the saved file unless the instruction explicitly "
    "requires the file listed in a file manager/folder view; do not reject "
    "solely because no file-manager window is open. "
    "Interpret noisy user instructions by intent as well: speech-to-text or "
    "typing errors, phonetic spellings, split/joined words and filler noise "
    "are not grounds to reject an otherwise correct result. Correct obvious "
    "identifier typos in context (for example spoken 'name at gmail dot com' "
    "or an obvious Gmail task written as 'rategmail.com' means gmail.com) "
    "while still honoring explicit quoted literal and positional requirements "
    "above. Evaluate only requirements actually stated by the user: do not "
    "require optional fields the planner merely attempted or invented (for "
    "example an email Subject when the user only asked to draft a recipient "
    "and message); leaving unrequested fields blank is fine. Conversely, a "
    "missing or wrong requested recipient, subject, body, path, or location "
    "must not be accepted merely because the action history intended it. "
    "If the target or expected result is not visible, answer verified false. "
    "Reply "
    "with ONLY a JSON object of the form "
    '{"verified": true or false, "reason": "<one short sentence>", '
    '"confidence": <number from 0.0 to 1.0>}.'
)


_CREATIVE_INSTRUCTION_RE = re.compile(
    r"\b(draw|create|write|type|edit|modify|paint|sketch|annotate|"
    r"draft|compose|fill\s+(?:in|out)|insert)\b", re.I)
_ACTION_LINE_RE = re.compile(r"^([A-Za-z_]+)\b")
_TYPE_TEXT_RE = re.compile(r"\btext=(['\"])(.*?)\1", re.S)


def _looks_like_navigation_text(text: str) -> bool:
    t = str(text or "").strip().lower()
    return t.startswith(("http://", "https://", "www.", "file://", "/", "~/"))


def creation_provenance_error(instruction: str, history) -> str | None:
    """Deterministic gate for creation/edit instructions.

    If the user asked to draw/create/write/edit content, a verified screen
    containing matching content is not enough when the executed actions
    only navigated/waited (e.g. Excalidraw restored an existing drawing).
    Requires at least one non-navigation creation/modification action.
    """
    if not _CREATIVE_INSTRUCTION_RE.search(str(instruction or "")):
        return None
    for raw in list(history or []):
        line = str(raw or "").strip()
        if not line or line.startswith(("user:", "agent:", "FAILED")):
            continue
        m = _ACTION_LINE_RE.match(line)
        if not m:
            continue
        kind = m.group(1).lower()
        if kind in ("click", "double_click", "right_click", "drag",
                    "annotate", "overlay_text"):
            return None
        if kind == "type":
            tm = _TYPE_TEXT_RE.search(line)
            if tm:
                text = tm.group(2)
                if text and not _looks_like_navigation_text(text):
                    return None
    return ("instruction asks to create/edit content, but executed actions "
            "show no creation/modification step (only navigation/waits)")


def _strip_json_fence(content: str) -> str:
    text = content.strip()
    if not (text.startswith("```") and text.endswith("```")):
        return text
    inner = text[3:-3].strip()
    if not inner:
        return inner
    if "\n" in inner:
        lines = inner.splitlines()
        first = lines[0].strip()
        # Drop an optional language tag line (e.g. ```json).
        if first and not first.startswith(("{", "[")):
            return "\n".join(lines[1:]).strip()
        return inner
    # Single-line fence: ```json {...}``` or ```{...}```.
    match = re.match(r"^[A-Za-z0-9_+.-]+\s+(.+)$", inner, re.S)
    if match and match.group(1).lstrip().startswith(("{", "[")):
        return match.group(1).strip()
    return inner


def _loads_json(data: Any) -> Any:
    try:
        return json.loads(data)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise VerificationError("verifier returned invalid JSON") from exc


def _extract_verdict_object(reply: Any) -> dict[str, Any]:
    if isinstance(reply, (bytes, bytearray)):
        reply = reply.decode("utf-8", errors="replace")
    if isinstance(reply, str):
        reply = _loads_json(reply)
    if not isinstance(reply, dict):
        raise VerificationError("verifier response must be a JSON object")

    if "choices" in reply:
        choices = reply["choices"]
        if not isinstance(choices, list) or not choices:
            raise VerificationError("verifier response missing choices")
        first = choices[0]
        if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
            raise VerificationError("verifier response missing message")
        content = first["message"].get("content")
        if isinstance(content, dict):
            payload = content
        elif isinstance(content, str):
            payload = _loads_json(_strip_json_fence(content))
        else:
            raise VerificationError("verifier response missing message content")
    elif "message" in reply and isinstance(reply.get("message"), dict):
        content = reply["message"].get("content")
        if isinstance(content, dict):
            payload = content
        elif isinstance(content, str):
            payload = _loads_json(_strip_json_fence(content))
        else:
            raise VerificationError("verifier response missing message content")
    elif "verified" in reply:
        # Allow a transport to return the verdict object directly.
        payload = reply
    else:
        raise VerificationError("verifier response missing choices")

    if not isinstance(payload, dict):
        raise VerificationError("verifier verdict must be a JSON object")
    return payload


def parse_verifier_reply(reply: Any) -> VerificationResult:
    """Parse a chat-completion response (or verdict object) into a result.

    Raises :class:`VerificationError` for malformed JSON, missing or
    non-boolean ``verified`` fields, or non-numeric confidence values.
    """
    payload = _extract_verdict_object(reply)
    if "verified" not in payload:
        raise VerificationError("verifier JSON missing 'verified'")
    verified = payload["verified"]
    if not isinstance(verified, bool):
        raise VerificationError("verifier 'verified' must be a boolean")

    reason_raw = payload.get("reason", "")
    if reason_raw is None:
        reason = ""
    elif isinstance(reason_raw, str):
        reason = reason_raw.strip()
    else:
        reason = str(reason_raw)

    conf_raw = payload.get("confidence")
    if conf_raw is None:
        confidence: float | None = None
    elif isinstance(conf_raw, bool) or not isinstance(conf_raw, (int, float)):
        raise VerificationError("verifier 'confidence' must be a number")
    else:
        try:
            number = float(conf_raw)
        except (OverflowError, ValueError, TypeError) as exc:
            raise VerificationError("verifier 'confidence' must be finite") from exc
        if not math.isfinite(number):
            raise VerificationError("verifier 'confidence' must be finite")
        confidence = max(0.0, min(1.0, number))

    return VerificationResult(
        verified=verified,
        reason=reason,
        confidence=confidence,
    )


_VERIFIER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_VERIFIER_IMAGE_BUDGET = 220_000  # base64 bytes of image payload


def _jpeg_data_url(frame: Any, max_width: int,
                   max_bytes: int) -> str | None:
    """Encode a frame as a size-bounded JPEG data URL (Pillow optional)."""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        pixels = getattr(frame, "pixels", None)
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
        if pixels and width > 0 and height > 0:
            raw_px = bytes(pixels)
            if len(raw_px) < width * height * 3:
                return None
            img = Image.frombytes("RGB", (width, height), raw_px[:width * height * 3])
        else:
            encoded = getattr(frame, "encoded", None)
            if not encoded:
                return None
            img = Image.open(io.BytesIO(bytes(encoded))).convert("RGB")
        if max_width and img.width > max_width:
            ratio = max_width / float(img.width)
            img = img.resize((max_width, max(1, int(round(img.height * ratio)))),
                             Image.LANCZOS)
        quality = 82
        for _ in range(8):
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            b64_len = (len(data) + 2) // 3 * 4
            if b64_len <= max_bytes:
                return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
            if quality > 45:
                quality -= 12
            elif img.width > 360:
                img = img.resize((max(320, int(img.width * 0.75)),
                                  max(1, int(img.height * 0.75))),
                                 Image.LANCZOS)
            else:
                break
    except Exception:
        return None
    return None


class OpenAICompatibleVerifier:
    """Strict JSON task-completion verifier over an OpenAI-compatible API."""

    name = "openai-compatible"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        timeout: float = 25.0,
        transport: Transport | None = None,
        max_image_width: int = 1920,
    ) -> None:
        self.api_key = api_key or ""
        self.base_url = base_url
        self.model = model
        self.timeout = timeout
        self._transport = transport
        self.max_image_width = int(max_image_width) if max_image_width else 0
        self.image_max_bytes = _VERIFIER_IMAGE_BUDGET
        self._session_id = uuid.uuid4().hex
        self._last_image_info: dict[str, Any] = {}
        _remember_secret(self.api_key)

    @property
    def backend(self) -> str:
        return f"openai-compatible:{self.model}"

    def _image_data_url(self, frame: Any) -> str | None:
        self._last_image_info = {}
        if frame is None:
            return None
        has_image = bool(
            getattr(frame, "pixels", None) or getattr(frame, "encoded", None)
        )
        if not has_image:
            return None
        png = None
        try:
            # Reuse the provider's stdlib downscaler; fall back to the full
            # PNG if the provider module or frame attributes are unusual.
            from .providers import _downscaled_png

            png, _factor = _downscaled_png(frame, self.max_image_width)
        except Exception:
            try:
                png = frame_png(frame)
            except Exception:
                return None
        png_b64_len = (len(png) + 2) // 3 * 4
        if png_b64_len <= self.image_max_bytes:
            self._last_image_info = {"mime": "image/png", "bytes": len(png),
                                     "base64_bytes": png_b64_len,
                                     "max_bytes": self.image_max_bytes}
            return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        # Large screenshot: JPEG + byte budget keeps verifier bodies small
        # (large PNG data URLs were causing gateway 403/413 responses).
        jpeg = _jpeg_data_url(frame, self.max_image_width or 1920,
                              self.image_max_bytes)
        if jpeg is not None:
            self._last_image_info = {
                "mime": "image/jpeg",
                "base64_bytes": len(jpeg.split(",", 1)[-1]),
                "max_bytes": self.image_max_bytes,
            }
            return jpeg
        # Stdlib fallback: shrink the PNG harder, or omit the image rather than
        # sending a multi-megabyte payload.
        try:
            from .providers import _downscaled_png

            for width in (640, 480, 320):
                png, _factor = _downscaled_png(frame, width)
                size = (len(png) + 2) // 3 * 4
                if size <= self.image_max_bytes:
                    self._last_image_info = {
                        "mime": "image/png", "bytes": len(png),
                        "base64_bytes": size,
                        "max_bytes": self.image_max_bytes}
                    return ("data:image/png;base64,"
                            + base64.b64encode(png).decode("ascii"))
        except Exception:
            pass
        self._last_image_info = {
            "mime": None, "base64_bytes": png_b64_len,
            "max_bytes": self.image_max_bytes, "omitted": True}
        return None

    def _build_payload(
        self,
        instruction: str,
        frame: Any,
        history: list[str] | None,
        result_events: list[Any] | None,
    ) -> dict[str, Any]:
        events = list(result_events or [])
        recent = [str(h) for h in list(history or [])[-20:]]
        preview_actions = {
            action
            for event in events
            if _event_kind(event) == "dry-run"
            for action in [_event_action(event)]
            if action
        }
        executed_recent: list[str] = []
        preview_recent: list[str] = []
        failed_recent: list[str] = []
        for entry in recent:
            if entry in preview_actions:
                preview_recent.append(entry)
            elif _FAILURE_HISTORY_RE.search(entry):
                failed_recent.append(entry)
            else:
                executed_recent.append(entry)

        lines = [f"Instruction:\n{instruction}", "Actions executed so far (most recent last):"]
        if executed_recent:
            lines.extend(f"- {entry}" for entry in executed_recent)
        else:
            lines.append("- (none)")
        if failed_recent:
            lines.append(
                "Failed action attempts in history (NOT evidence of completed actions):"
            )
            lines.extend(f"- {entry}" for entry in failed_recent)
        if preview_recent:
            lines.append(
                "Dry-run previewed actions (NOT executed; no desktop input sent):"
            )
            lines.extend(f"- {entry}" for entry in preview_recent)

        context_lines: list[str] = []
        seen_context: set[str] = set()
        for event in events:
            kind = _event_kind(event)
            if kind not in _CONTEXT_EVENT_KINDS:
                continue
            text = _event_text(event)
            action = _event_action(event)
            detail = text
            if action and action not in detail:
                detail = f"{detail} ({action})" if detail else action
            line = f"- {kind}: {detail}" if detail else f"- {kind}"
            if line not in seen_context:
                seen_context.add(line)
                context_lines.append(line)
        if context_lines:
            lines.append(
                "Preview/failure events (NOT evidence of completed actions):"
            )
            lines.extend(context_lines[-20:])
        if any(_event_kind(event) == "dry-run" for event in events):
            lines.append(
                "Mode context: dry-run preview — actions marked dry-run sent no "
                "desktop input and cannot verify task completion."
            )

        planner_done = any(_event_kind(event) == "planner-done" for event in events)
        if planner_done:
            lines.append(
                "Planner reported done, but verify it yourself from the latest screenshot."
            )

        text = "\n".join(lines)
        image_url = self._image_data_url(frame)
        if image_url is None:
            user_content: Any = text
        else:
            user_content = [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        try:
            from .providers import _is_opencode_base_url
            if _is_opencode_base_url(self.base_url):
                payload["reasoning_effort"] = "none"
        except Exception:
            pass
        return payload

    def _post(self, payload: dict[str, Any]) -> str:
        url = self.base_url.rstrip("/") + "/chat/completions"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": _VERIFIER_USER_AGENT,
                # OpenCode Go/Zen expects a client session header (same as
                # the planner provider) — omit it and requests can be rejected.
                "x-opencode-session": self._session_id,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                raw = exc.read(4096)
                if isinstance(raw, (bytes, bytearray)):
                    raw = bytes(raw).decode("utf-8", "replace")
                body = redact(str(raw), extra=(self.api_key,))[:300]
            except Exception:
                body = ""
            detail = f": {body}" if body else ""
            raise VerificationError(
                f"verifier HTTP {exc.code}{detail}") from exc
        except urllib.error.URLError as exc:
            reason = redact(str(getattr(exc, "reason", exc)),
                            extra=(self.api_key,))
            raise VerificationError(
                f"verifier request failed: URLError: {reason}") from exc

    def verify(
        self,
        instruction: str,
        frame: Any = None,
        history: list[str] | None = None,
        result_events: list[Any] | None = None,
        attempts: int = 1,
    ) -> VerificationResult:
        if self._transport is None and not self.api_key:
            raise VerificationError(
                "OPENAI_API_KEY is not set for the verifier "
                "(set it or choose the heuristic verifier)"
            )

        active = _logging_active()
        call_id = _logging_utils.new_call_id() if active else None
        start = time.perf_counter()
        payload = self._build_payload(instruction, frame, history, result_events)
        reply_for_log = None
        parsed_dict = None
        error_for_log = None
        try:
            try:
                if self._transport is not None:
                    reply = self._transport(payload)
                else:
                    reply = self._post(payload)
            except VerificationError as exc:
                error_for_log = redact(str(exc), extra=(self.api_key,))
                raise
            except Exception as exc:
                message = redact(str(exc), extra=(self.api_key,))
                error_for_log = (
                    f"verifier request failed: {type(exc).__name__}: {message}"
                )
                raise VerificationError(
                    f"verifier request failed: {type(exc).__name__}: {message}"
                ) from exc
            reply_for_log = reply

            try:
                parsed = parse_verifier_reply(reply)
            except VerificationError as exc:
                message = redact(str(exc), extra=(self.api_key,))
                error_for_log = message
                raise VerificationError(message) from exc
            parsed.backend = self.backend
            parsed.latency_ms = (time.perf_counter() - start) * 1000.0
            parsed_dict = {
                "verified": parsed.verified,
                "reason": parsed.reason,
                "confidence": parsed.confidence,
                "backend": parsed.backend,
                "latency_ms": parsed.latency_ms,
            }
            return parsed
        finally:
            if active:
                try:
                    response_log = {
                        "reply": reply_for_log,
                        "verified": (parsed_dict or {}).get("verified"),
                        "reason": (parsed_dict or {}).get("reason"),
                        "confidence": (parsed_dict or {}).get("confidence"),
                        "verdict": parsed_dict,
                    }
                    _logging_utils.log_model_call(
                        "verifier.openai-compatible",
                        model=self.model,
                        backend="openai-compatible",
                        endpoint=_safe_log_endpoint(
                            self.base_url.rstrip("/")
                            + "/chat/completions",
                            self.api_key),
                        request=payload,
                        response=response_log,
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "attempts": attempts,
                            "timeout": self.timeout,
                            "max_image_width": self.max_image_width,
                            "transport": ("injected"
                                          if self._transport is not None
                                          else "urllib"),
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass


_OLLAYA_VERIFIER_DEFAULT_TIMEOUT = 8.0


def _ollaya_verifier_timeout() -> float:
    """Resolve the Ollaya vision verifier timeout from env or default.

    Keeps the old ``OPENSKYDIVE_OLLAYA_TIMEOUT`` override working while also
    accepting a verifier-specific override; ignores invalid/non-positive
    values and falls back to a shorter default (8s instead of 20s) so a
    stuck local daemon does not stall completion verification.
    """
    for name in (
        "OPENSKYDIVE_OLLAYA_VERIFIER_TIMEOUT",
        "OPENSKYDIVE_OLLAYA_TIMEOUT",
    ):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return _OLLAYA_VERIFIER_DEFAULT_TIMEOUT


class OllayaVerifier:
    """Fast local visual verifier using Ollaya's vision decision models.

    Defaults to ``d1:3b-vision`` on the user-level Ollaya 0.18 daemon
    (``http://127.0.0.1:11436``); override with ``OPENSKYDIVE_OLLAYA_VISION_URL``
    / ``OPENSKYDIVE_OLLAYA_URL``.  It sends the downscaled PNG frame plus a
    compact task/action state and asks two typed questions (completion
    probability + screen status); completion requires both high probability
    and a ``completed`` choice, so low-confidence screens are not accepted.
    """

    name = "ollaya"

    def __init__(
        self,
        model: str = "d1:3b-vision",
        base_url: str | None = None,
        timeout: float | None = None,
        threshold: float | None = None,
        max_image_width: int = 960,
        transport: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.model = str(model or "d1:3b-vision").strip() or "d1:3b-vision"
        self.base_url = str(
            base_url
            or os.environ.get("OPENSKYDIVE_OLLAYA_VISION_URL")
            or os.environ.get("OPENSKYDIVE_OLLAYA_URL")
            or "http://127.0.0.1:11436"
        ).strip().rstrip("/")
        if timeout is None:
            timeout = _ollaya_verifier_timeout()
        self.timeout = float(timeout or _OLLAYA_VERIFIER_DEFAULT_TIMEOUT)
        if threshold is None:
            try:
                threshold = float(os.environ.get(
                    "OPENSKYDIVE_OLLAYA_VERIFIER_THRESHOLD", "0.58"))
            except Exception:
                threshold = 0.58
        self.threshold = float(threshold)
        try:
            self.min_completed_prob = float(os.environ.get(
                "OPENSKYDIVE_OLLAYA_MIN_COMPLETED_PROB", "0.40"))
        except Exception:
            self.min_completed_prob = 0.40
        self.max_image_width = int(max_image_width or 0)
        self._transport = transport
        self.api_key = os.environ.get("OLLAYA_API_KEY", "").strip()
        self._lock = threading.Lock()

    @property
    def backend(self) -> str:
        return f"ollaya:{self.model}"

    def _image_data_url(self, frame: Any) -> str | None:
        if frame is None:
            return None
        pixels = getattr(frame, "pixels", None)
        encoded = getattr(frame, "encoded", None)
        if not pixels and not encoded:
            return None
        try:
            from PIL import Image
            import io as _io
            if pixels and getattr(frame, "width", 0) and getattr(frame, "height", 0):
                w, h = int(frame.width), int(frame.height)
                raw = bytes(pixels)
                if len(raw) < w * h * 3:
                    return None
                im = Image.frombytes("RGB", (w, h), raw[:w * h * 3])
            else:
                im = Image.open(_io.BytesIO(bytes(encoded))).convert("RGB")
            if self.max_image_width and im.width > self.max_image_width:
                im = im.copy()
                im.thumbnail((self.max_image_width, self.max_image_width),
                             Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, "PNG")
            return "data:image/png;base64," + base64.b64encode(
                buf.getvalue()).decode("ascii")
        except Exception:
            return None

    @staticmethod
    def _state_text(instruction: str, history, result_events) -> str:
        # Calibration: d1:3b-vision is a small typed decision model; long
        # action/history prose drowned out the screenshot (playing YouTube
        # scored 0.32 vs 0.73 with the concise task-only state). Keep state
        # minimal — the screenshot is the evidence.
        return f"Task: {str(instruction or '')[:600]}"

    def _build_payload(self, instruction, frame, history, result_events):
        image_url = self._image_data_url(frame)
        if image_url is None:
            raise VerificationError(
                "Ollaya vision verifier needs a screenshot frame (no image "
                "available to send)")
        questions = {
            "completed": {
                "type": "noul",
                "instructions": (
                    "The user's intended requested result is visibly completed "
                    "on screen — not paused, halfway, or failed. Interpret noisy "
                    "speech-to-text or typing mistakes by intent and do not "
                    "require unrequested optional fields."),
            },
            "status": {
                "type": "choice",
                "instructions": "What is the state of the task on screen?",
                "criteria": {
                    "completed": "requested result achieved and visibly active",
                    "in_progress": "partial progress, still loading or mid-task",
                    "paused": "target opened but inactive/paused",
                    "failed": "error or wrong screen",
                },
            },
        }
        payload = {
            "model": self.model,
            "state": self._state_text(instruction, history, result_events),
            "images": [image_url],
            "questions": questions,
            "keep_alive": "5m",
        }
        return payload, questions

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            out = self._transport(payload)
            if not isinstance(out, dict):
                raise VerificationError("ollaya verifier returned non-object")
            return out
        req = urllib.request.Request(
            self.base_url + "/api/decide",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(2048)
                if isinstance(raw, (bytes, bytearray)):
                    raw = bytes(raw).decode("utf-8", "replace")
                body = redact(str(raw), extra=(self.api_key,))[:240]
            except Exception:
                body = ""
            raise VerificationError(
                f"ollaya verifier HTTP {exc.code}"
                + (f": {body}" if body else "")) from exc
        except urllib.error.URLError as exc:
            raise VerificationError(
                "ollaya verifier request failed: "
                + redact(str(getattr(exc, "reason", exc)),
                         extra=(self.api_key,))) from exc
        except Exception as exc:
            raise VerificationError(
                "ollaya verifier failed: "
                + redact(f"{type(exc).__name__}: {exc}",
                         extra=(self.api_key,))) from exc

    def verify(
        self,
        instruction: str,
        frame: Any = None,
        history: list[str] | None = None,
        result_events: list[Any] | None = None,
        attempts: int = 1,
    ) -> VerificationResult:
        active = _logging_active()
        start = time.perf_counter()
        call_id = _logging_utils.new_call_id() if active else None
        payload = response = None
        error_for_log = None
        result = None
        try:
            payload, questions = self._build_payload(
                instruction, frame, history, result_events)
            response = self._post(payload)
            answers = response.get("answers") if isinstance(response, dict) else None
            if not isinstance(answers, dict):
                raise VerificationError(
                    "ollaya verifier response missing answers object")
            comp = answers.get("completed") or {}
            noul = comp.get("noul") if isinstance(comp, dict) else None
            if isinstance(noul, bool) or not isinstance(noul, (int, float)) \
                    or not math.isfinite(float(noul)) \
                    or not 0.0 <= float(noul) <= 1.0:
                raise VerificationError(
                    "ollaya verifier response has invalid completed probability")
            noul = float(noul)
            status = answers.get("status") or {}
            choice = str(status.get("choice") or "") if isinstance(status, dict) else ""
            conf = status.get("confidence") if isinstance(status, dict) else None
            try:
                conf = float(conf) if conf is not None and not isinstance(conf, bool) else None
            except Exception:
                conf = None
            probs = status.get("probabilities") if isinstance(status, dict) else None
            # Trust the calibrated noul probability, but also require the
            # choice head's completed probability floor: a blank Calculator
            # screen scored noul=0.67 while completed prob was only 0.30-0.35
            # (choice in_progress/completed low confidence).  Rejections go
            # to EscalatingVerifier's stronger LLM check, so this only avoids
            # false positives and lets genuine edge cases escalate.
            completed_prob = None
            if probs and isinstance(probs, dict):
                try:
                    completed_prob = float(probs.get("completed"))
                except Exception:
                    completed_prob = None
            if completed_prob is None:
                completed_prob = 1.0 if choice == "completed" else 0.0
            verified = bool(noul >= self.threshold
                            and completed_prob >= self.min_completed_prob)
            if verified:
                reason = (
                    f"Ollaya vision {self.model}: requested result visibly "
                    f"achieved on screen (completed={noul:.2f}, "
                    f"completed_prob={completed_prob:.2f}, status={choice}, "
                    f"confidence={conf if conf is not None else 0:.2f})")
            else:
                if noul >= self.threshold and completed_prob < self.min_completed_prob:
                    why = (f"completed-state probability {completed_prob:.2f} "
                           f"below floor {self.min_completed_prob:.2f}")
                else:
                    why = (f"completed probability {noul:.2f} "
                           f"(threshold {self.threshold:.2f})")
                reason = (
                    f"Ollaya vision {self.model}: completion not confirmed — "
                    f"status={choice or 'unknown'}"
                    + (f" (confidence {conf:.2f})" if conf is not None else "")
                    + f", {why}")
                if probs and isinstance(probs, dict):
                    try:
                        reason += " [" + ", ".join(
                            f"{k}={float(v):.2f}" for k, v in probs.items()) + "]"
                    except Exception:
                        pass
            result = VerificationResult(
                verified=verified, reason=reason,
                confidence=noul, backend=self.backend,
                latency_ms=(time.perf_counter() - start) * 1000.0)
            return result
        except Exception as exc:
            error_for_log = redact(
                str(exc) if isinstance(exc, VerificationError)
                else f"{type(exc).__name__}: {exc}",
                extra=(self.api_key,))
            if isinstance(exc, VerificationError):
                raise
            raise VerificationError(error_for_log) from exc
        finally:
            if active:
                try:
                    _logging_utils.log_model_call(
                        "verifier.ollaya",
                        model=self.model,
                        backend="ollaya",
                        endpoint=_safe_log_endpoint(
                            self.base_url + "/api/decide", self.api_key),
                        request=payload,
                        response=response,
                        duration_ms=(time.perf_counter() - start) * 1000.0,
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "attempts": attempts,
                            "threshold": self.threshold,
                            "max_image_width": self.max_image_width,
                            "vision": True,
                        },
                        call_id=call_id,
                    )
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Configuration helper


_STRICT_POSITION_RE = re.compile(
    r"\b(?:cell|row|column|sheet|field)\s+[A-Z]{1,3}\d{1,4}\b"
    r"|\bin\s+[A-Z]{1,3}\d{1,4}\b"
    r"|\b(?:placeholder|title\s+(?:box|placeholder)|text\s+box)\b", re.I)
_QUOTED_LITERAL_RE = re.compile(
    r"""(?:^|[\s(,:;])["'`][^"'`]{2,}["'`](?=$|[\s).,;:!?])""")


def requires_strict_position_verification(instruction: str) -> bool:
    """Explicit positions/literals need a vision check, not D1's fast path.

    Real mismatches: Calc formula showed 579 in C12 while A1 was requested
    (D1 completed=0.58 accepted wrong cell); Impress slide stayed blank with
    quoted title text absent while D1 accepted after only closing the
    template dialog.  For explicit grid/field coordinates, named
    placeholders, or quoted literal text, escalate to the LLM verifier even
    when the fast local verifier approves and honor the fallback verdict.
    """
    text = str(instruction or "")
    return bool(_STRICT_POSITION_RE.search(text)
                or _QUOTED_LITERAL_RE.search(text))


class _VerifyCall:
    """Result box for a verifier call running on a daemon thread."""

    __slots__ = ("cond", "done", "result", "exc", "thread")

    def __init__(self, cond: threading.Condition) -> None:
        self.cond = cond
        self.done = False
        self.result: VerificationResult | None = None
        self.exc: Exception | None = None
        self.thread: threading.Thread | None = None


def _start_verify_call(
    verifier: Any,
    instruction: str,
    kwargs: dict[str, Any],
    cond: threading.Condition,
    on_error: Callable[[], None] | None = None,
) -> _VerifyCall:
    call = _VerifyCall(cond)

    def run() -> None:
        result: VerificationResult | None = None
        error: Exception | None = None
        try:
            result = verifier.verify(instruction, **kwargs)
        except Exception as exc:
            error = exc
            if on_error is not None:
                try:
                    on_error()
                except Exception:
                    pass
        finally:
            with cond:
                call.result = result
                call.exc = error
                call.done = True
                cond.notify_all()

    thread = threading.Thread(
        target=run,
        name=f"verify-{getattr(verifier, 'name', 'verifier') or 'verifier'}",
        daemon=True,
    )
    call.thread = thread
    thread.start()
    return call


class EscalatingVerifier:
    """Fast local primary verifier with stronger fallback on rejection.

    The Ollaya d1:3b-vision verifier is fast (~0.6s warm) but can score
    valid static screens (e.g. a dark text editor showing a saved file)
    below its threshold.  Escalation asks the configured LLM vision
    verifier only when the primary rejects or errors, so confirmed
    completions stay fast while false negatives are re-checked
    independently.  Failures still fail: the fallback must also approve.

    To hide the primary's occasional long timeout, the primary runs on a
    daemon worker thread.  If it has not answered within ``hedge_s`` seconds
    the fallback starts concurrently as a hedge: fallback approval wins (it
    would have been needed after a rejection or strict recheck anyway),
    non-strict fallback rejection still waits for a possibly-accepting
    primary, and a strict fallback rejection decides immediately.  After an
    explicit primary error/timeout the instance remembers the primary is
    unhealthy and routes subsequent calls straight to the fallback.
    """

    DEFAULT_HEDGE_S = 1.0

    def __init__(
        self,
        primary: Any,
        fallback: Any,
        hedge_s: float | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.name = str(getattr(primary, "name", "") or "escalating")
        self.backend = str(getattr(primary, "backend", "") or self.name)
        if hedge_s is None:
            hedge_s = self.DEFAULT_HEDGE_S
            raw = os.environ.get("OPENSKYDIVE_VERIFY_HEDGE_S", "").strip()
            if raw:
                try:
                    parsed = float(raw)
                except (TypeError, ValueError):
                    parsed = None
                if parsed is not None and math.isfinite(parsed) and parsed >= 0:
                    hedge_s = parsed
        try:
            self.hedge_s = max(0.0, float(hedge_s))
        except (TypeError, ValueError):
            self.hedge_s = self.DEFAULT_HEDGE_S
        # Per-instance (per-run/session) circuit breaker: once the primary
        # explicitly errors/times out, skip it on later verification attempts.
        self.primary_unhealthy = False

    def _mark_primary_unhealthy(self) -> None:
        self.primary_unhealthy = True

    def _primary_name(self) -> str:
        return str(getattr(self.primary, "name", "") or "primary")

    def _annotate(
        self,
        fallback_verdict: VerificationResult,
        verdict: VerificationResult | None,
        strict: bool,
        *,
        hedged_pending: bool = False,
    ) -> VerificationResult:
        # Keep the primary's fast-path context in the reason for debugging
        # while advertising the fallback backend that actually decided.
        try:
            if not getattr(fallback_verdict, "verified", False):
                return fallback_verdict
            primary_name = self._primary_name()
            if hedged_pending:
                if strict:
                    suffix = (
                        f"[hedged: rechecked for explicit target/literal "
                        f"after {primary_name} still pending]")
                else:
                    suffix = (
                        f"[hedged: escalated after {primary_name} "
                        f"still pending]")
                prior_reason = str(
                    getattr(fallback_verdict, "reason", "") or "")
                fallback_verdict.reason = (
                    f"{prior_reason} {suffix}" if prior_reason else suffix)
                return fallback_verdict
            prior = getattr(verdict, "reason", "") if verdict is not None else ""
            if prior:
                primary_verified = (
                    verdict is not None
                    and getattr(verdict, "verified", False) is True)
                if strict and primary_verified:
                    fallback_verdict.reason = (
                        f"{fallback_verdict.reason} "
                        f"[rechecked for explicit target/literal after "
                        f"{primary_name}: {prior}]")
                else:
                    fallback_verdict.reason = (
                        f"{fallback_verdict.reason} "
                        f"[escalated after {primary_name} "
                        f"unverified: {prior}]")
        except Exception:
            pass
        return fallback_verdict

    def _handle_fallback_error(
        self,
        verdict: VerificationResult | None,
        primary_exc: Exception | None,
        strict: bool,
        fallback_exc: Exception,
    ) -> VerificationResult:
        primary_verified = (
            verdict is not None
            and getattr(verdict, "verified", False) is True)
        if verdict is not None and not (strict and primary_verified):
            return verdict
        if primary_exc is not None:
            raise primary_exc
        raise fallback_exc

    def _verify_after_primary(
        self,
        instruction: str,
        kwargs: dict[str, Any],
        strict: bool,
        verdict: VerificationResult | None,
        primary_exc: Exception | None,
    ) -> VerificationResult:
        primary_verified = (
            verdict is not None
            and getattr(verdict, "verified", False) is True)
        if primary_verified and not strict:
            return verdict
        try:
            fallback_verdict = self.fallback.verify(instruction, **kwargs)
        except Exception as fallback_exc:
            return self._handle_fallback_error(
                verdict, primary_exc, strict, fallback_exc)
        return self._annotate(fallback_verdict, verdict, strict)

    def verify(
        self,
        instruction: str,
        frame: Any = None,
        history: list[str] | None = None,
        result_events: list[Any] | None = None,
        attempts: int = 1,
    ) -> VerificationResult:
        strict = requires_strict_position_verification(instruction)
        kwargs: dict[str, Any] = {
            "frame": frame,
            "history": history,
            "result_events": result_events,
            "attempts": attempts,
        }
        # Strict instructions always require the fallback LLM verdict; the
        # local Ollaya primary cannot change the outcome, yet previously
        # consumed a call (and often a ~20 s timeout) before escalation.
        if strict:
            fallback_verdict = self.fallback.verify(instruction, **kwargs)
            try:
                if getattr(fallback_verdict, "verified", False):
                    reason = str(getattr(fallback_verdict, "reason", "") or "")
                    suffix = ("[rechecked for explicit target/literal: "
                              "local primary skipped]")
                    fallback_verdict.reason = (
                        f"{reason} {suffix}" if reason else suffix)
            except Exception:
                pass
            return fallback_verdict
        if self.primary_unhealthy:
            return self.fallback.verify(instruction, **kwargs)

        cond = threading.Condition()
        primary_call = _start_verify_call(
            self.primary,
            instruction,
            kwargs,
            cond,
            on_error=self._mark_primary_unhealthy,
        )
        with cond:
            if not primary_call.done:
                cond.wait_for(lambda: primary_call.done, timeout=self.hedge_s)
            primary_done = primary_call.done
        if primary_done:
            return self._verify_after_primary(
                instruction,
                kwargs,
                strict,
                primary_call.result,
                primary_call.exc,
            )

        # Primary is slow: hedge by starting the fallback concurrently.
        fallback_call = _start_verify_call(
            self.fallback, instruction, kwargs, cond)
        while True:
            with cond:
                if not primary_call.done and not fallback_call.done:
                    cond.wait_for(
                        lambda: primary_call.done or fallback_call.done)
            with cond:
                p_done = primary_call.done
                f_done = fallback_call.done
            if f_done:
                fb_verdict = fallback_call.result
                fb_exc = fallback_call.exc
                if fb_exc is not None:
                    if not p_done:
                        with cond:
                            cond.wait_for(lambda: primary_call.done)
                    return self._handle_fallback_error(
                        primary_call.result,
                        primary_call.exc,
                        strict,
                        fb_exc,
                    )
                if (
                    fb_verdict is not None
                    and getattr(fb_verdict, "verified", False) is True
                ):
                    if p_done:
                        return self._annotate(
                            fb_verdict, primary_call.result, strict)
                    return self._annotate(
                        fb_verdict, None, strict, hedged_pending=True)
                # Fallback rejected.  Strict verification defers to it even
                # while the primary is still running; otherwise wait for a
                # primary approval that would have won without escalation.
                if strict:
                    return fb_verdict
                if p_done:
                    p_verdict = primary_call.result
                    if (
                        p_verdict is not None
                        and getattr(p_verdict, "verified", False) is True
                    ):
                        return p_verdict
                    return fb_verdict
                with cond:
                    cond.wait_for(lambda: primary_call.done)
                continue

            # Fallback is still running; primary completed while hedging.
            p_verdict = primary_call.result
            if (
                p_verdict is not None
                and getattr(p_verdict, "verified", False) is True
                and not strict
            ):
                return p_verdict
            with cond:
                cond.wait_for(lambda: fallback_call.done)
            continue


def resolve_verifier(
    spec: str | None,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    transport: Transport | None = None,
) -> HeuristicVerifier | OpenAICompatibleVerifier | None:
    """Resolve a verifier spec string.

    ``None`` / ``"off"`` -> disabled; ``"heuristic"`` / ``"local"`` ->
    :class:`HeuristicVerifier`; ``"openai-compatible"`` or
    ``"openai-compatible:<model>"`` -> :class:`OpenAICompatibleVerifier`
    using explicit arguments or ``OPENAI_API_KEY``, ``OPENAI_BASE_URL`` and
    ``OPENAI_MODEL``.  Unknown specs raise ``ValueError``.
    """
    if spec is None:
        return None
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("verifier spec must not be empty (use 'off' to disable)")
    lowered = cleaned.lower()
    if lowered == "off":
        return None
    if lowered in ("heuristic", "local"):
        return HeuristicVerifier()

    if lowered == "ollaya" or lowered.startswith("ollaya:"):
        model_override = (
            cleaned[len("ollaya") + 1:].strip()
            if lowered.startswith("ollaya:")
            else ""
        )
        if lowered.startswith("ollaya:") and not model_override:
            raise ValueError("verifier model after ':' must not be empty")
        return OllayaVerifier(
            model=model_override or "d1:3b-vision",
            transport=transport,
        )

    prefix = "openai-compatible"
    if lowered == prefix or lowered.startswith(prefix + ":"):
        has_suffix = lowered.startswith(prefix + ":")
        model_override = (
            cleaned[len(prefix) + 1 :].strip()
            if has_suffix
            else ""
        )
        if has_suffix and not model_override:
            raise ValueError("verifier model after ':' must not be empty")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError("verifier model must not be empty")
        key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        if not key and transport is None:
            raise ValueError("OPENAI_API_KEY is not set for the openai-compatible verifier")
        resolved_base = (
            base_url
            if base_url is not None
            else (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1")
        )
        explicit_model = model.strip() if isinstance(model, str) else ""
        resolved_model = (
            model_override
            or explicit_model
            or os.environ.get("OPENAI_MODEL")
            or "gpt-4o-mini"
        )
        return OpenAICompatibleVerifier(
            api_key=key,
            base_url=resolved_base,
            model=resolved_model,
            transport=transport,
        )

    raise ValueError(f"unknown verifier spec: {spec!r}")
