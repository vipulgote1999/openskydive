"""Long-session context compaction (port of Freefall PR #1173 idea).

Estimates prompt size (provider token counts when supplied, else a
chars/4 estimate); when usage reaches ``threshold * context_window`` older
turns beyond ``keep_turns`` are replaced by one redacted summary block
(goal, steps done, last error), keeping newest turns intact.  A summarizer
callable can produce the block; on failure or absence a deterministic local
summary is used so the task continues.  Pure stdlib; no secrets persisted.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .redact import redact

DEFAULT_CONTEXT_WINDOW = 128000
DEFAULT_COMPACTION_THRESHOLD = 0.7
DEFAULT_KEEP_TURNS = 2


def estimate_tokens(value: Any) -> int:
    """Conservative char/4 token estimate for text/messages/history."""
    if isinstance(value, (list, tuple)):
        return sum(estimate_tokens(v) for v in value)
    if isinstance(value, dict):
        return sum(estimate_tokens(v) for v in value.values())
    text = str(value or "")
    return max(1, int(math.ceil(len(text) / 4.0))) if text else 0


def _message_text(msg: Any) -> str:
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            return " ".join(str(part.get("text", "")) if isinstance(part, dict)
                             else str(part) for part in content)
        return str(content or "")
    return str(msg or "")


def _make_message(template: Any, text: str) -> Any:
    if isinstance(template, dict):
        out = dict(template)
        out["role"] = "system"
        out["content"] = text
        return out
    return text


def deterministic_summary(messages: Iterable[Any], *,
                          max_chars: int = 1200) -> str:
    """Local fallback summary: goal, recent steps, last error (redacted)."""
    lines = [ln.strip() for ln in (_message_text(m) for m in messages)
             if ln and ln.strip()]
    if not lines:
        return "[compacted earlier turns: (empty)]"
    goal = lines[0][:240]
    last_error = next((ln for ln in reversed(lines)
                       if any(tok in ln.lower() for tok in (
                           "error", "failed", "unverified", "denied",
                           "blocked", "timeout"))), "")
    recent = lines[1:][-6:]
    parts = [
        "[compacted earlier turns]",
        f"Goal: {redact(goal)}",
    ]
    if recent:
        parts.append("Steps done: " + " | ".join(
            redact(ln[:160]) for ln in reversed(recent)))
    if last_error:
        parts.append(f"Last error: {redact(last_error[:240])}")
    out = "\n".join(parts)
    try:
        out = redact(out)
    except Exception:
        pass
    if len(out) > max_chars:
        out = out[: max(0, max_chars - 1)] + "…"
    return out


@dataclass
class CompactionResult:
    messages: list
    compacted: bool
    before_tokens: int
    after_tokens: int
    summary: str | None = None


def compact_messages(messages: Iterable[Any], *,
                     summarizer: Callable[[list], str] | None = None,
                     context_window: int = DEFAULT_CONTEXT_WINDOW,
                     threshold: float = DEFAULT_COMPACTION_THRESHOLD,
                     keep_turns: int = DEFAULT_KEEP_TURNS,
                     prompt_tokens: int | None = None,
                     max_summary_chars: int = 1200,
                     redact_fn: Callable[[str], str] = redact,
                     ) -> CompactionResult:
    """Compact older messages when prompt usage crosses the threshold."""
    msgs = list(messages or [])
    window = max(1, int(context_window or DEFAULT_CONTEXT_WINDOW))
    try:
        thr = float(threshold)
    except Exception:
        thr = DEFAULT_COMPACTION_THRESHOLD
    before = int(prompt_tokens) if prompt_tokens is not None else estimate_tokens(msgs)
    if thr <= 0 or before < thr * window:
        return CompactionResult(msgs, False, before, before, None)
    keep_n = max(1, int(keep_turns or 1) * 2)
    leading_system: list[Any] = []
    rest = msgs
    while rest and isinstance(rest[0], dict) and str(
            rest[0].get("role", "")).lower() == "system":
        leading_system.append(rest[0])
        rest = rest[1:]
    if len(rest) <= keep_n:
        return CompactionResult(msgs, False, before, before, None)
    older, newest = rest[:-keep_n], rest[-keep_n:]
    # Keep the summary within what is left of the context budget so
    # compaction actually shrinks the prompt.
    keep_chars = sum(len(_message_text(m)) for m in newest)
    budget_chars = max(80, int(window * 4) - keep_chars - 64)
    summary_cap = max(80, min(int(max_summary_chars), budget_chars))
    summary = None
    if summarizer is not None:
        try:
            candidate = summarizer(list(older))
            if isinstance(candidate, str) and candidate.strip():
                summary = redact_fn(candidate.strip())[:summary_cap]
        except Exception:
            summary = None
    if not summary:
        summary = deterministic_summary(older, max_chars=summary_cap)
        try:
            summary = redact_fn(summary)
        except Exception:
            pass
    summary_msg = _make_message(older[0] if older else {}, summary)
    out = leading_system + [summary_msg] + newest
    after = estimate_tokens(out)
    return CompactionResult(out, True, before, after, summary)
