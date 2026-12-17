"""Run each streamed line once (ported from Freefall brain/stream_guard.py).

Text deltas carrying a reply offset and attempt number are reassembled in
order and deduplicated:
- a chunk already covered (same offset + same text) is dropped;
- a chunk ahead of a gap waits until the gap is filled;
- a new attempt passes on only text beyond what already ran, and a restart
  that disagrees with already-run lines is marked diverged (stop the turn).
Plain ``str`` deltas carry no position and pass through unchanged, because
the model may intentionally repeat a line.
"""
from __future__ import annotations

from dataclasses import dataclass

MAX_PENDING = 256


@dataclass(frozen=True)
class Delta:
    text: str
    offset: int = 0
    attempt: int = 0

    def __str__(self) -> str:
        return self.text


class StreamGuard:
    def __init__(self) -> None:
        self.text = ""
        self.attempt = 0
        self._got = ""
        self._pending: dict[int, str] = {}
        self.repeats = 0
        self.reordered = 0
        self.restarts = 0
        self.diverged: str | None = None

    @property
    def missing(self) -> int:
        return len(self._pending)

    def feed(self, chunk) -> str:
        if self.diverged is not None:
            return ""
        if not isinstance(chunk, Delta):
            self._got += str(chunk)
            return self._emit()
        if chunk.attempt < self.attempt:
            self.repeats += 1
            return ""
        if chunk.attempt > self.attempt:
            self.attempt = chunk.attempt
            self.restarts += 1
            self._got = ""
            self._pending.clear()
        o, s = int(chunk.offset), str(chunk.text)
        if o < 0:
            return self._stop("a chunk with a negative offset")
        end = o + len(s)
        have = len(self._got)
        if end <= have:
            if self._got[o:end] != s:
                return self._stop(
                    "the same part of the reply arrived with different text")
            self.repeats += 1
            return ""
        if o > have:
            if self._pending.get(o, s) != s:
                return self._stop(
                    "the same part of the reply arrived with different text")
            if o in self._pending:
                self.repeats += 1
                return ""
            if len(self._pending) >= MAX_PENDING:
                return self._stop("too many chunks out of order")
            self._pending[o] = s
            self.reordered += 1
            return ""
        if self._got[o:] != s[: have - o]:
            return self._stop(
                "the same part of the reply arrived with different text")
        self._got += s[have - o:]
        self._drain()
        return self._emit()

    def _drain(self) -> None:
        while self._pending:
            have = len(self._got)
            ready = [o for o in self._pending if o <= have]
            if not ready:
                return
            for o in sorted(ready):
                s = self._pending.pop(o)
                if o + len(s) <= len(self._got):
                    if self._got[o:o + len(s)] != s:
                        self._stop(
                            "the same part of the reply arrived with different text")
                        return
                    continue
                if self._got[o:] != s[: len(self._got) - o]:
                    self._stop(
                        "the same part of the reply arrived with different text")
                    return
                self._got += s[len(self._got) - o:]

    def _emit(self) -> str:
        if self.diverged is not None:
            return ""
        n = len(self.text)
        if len(self._got) <= n:
            if self.text[: len(self._got)] != self._got:
                return self._stop(
                    "the model started its reply over with different lines")
            return ""
        if self._got[:n] != self.text:
            return self._stop(
                "the model started its reply over with different lines")
        new = self._got[n:]
        self.text = self._got
        return new

    def _stop(self, why: str) -> str:
        self.diverged = why
        self._pending.clear()
        return ""
