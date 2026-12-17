"""Utterance gating/cleanup helpers (ported from Freefall utterance.py).

- ``heard_speech`` is False for silence so empty recordings never reach STT.
- ``clean_transcript`` strips non-speech tags that STT models emit for
  noise (``[BLANK_AUDIO]``, ``(coughing)``, ``♪`` ...) and returns "" when
  nothing spoken remains.
"""
from __future__ import annotations

import re
import unicodedata

from .vad import rms_dbfs

# Quieter than this in every 30 ms window: digital or near silence.
SILENCE_DBFS = -55.0
_WINDOW_S = 0.03

_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")


def heard_speech(pcm: bytes, rate: int) -> bool:
    step = max(2, int(rate * _WINDOW_S) * 2)
    return any(
        rms_dbfs(pcm[i:i + step]) > SILENCE_DBFS
        for i in range(0, len(pcm), step)
    )


def clean_transcript(text: str) -> str:
    """The spoken words only; "" when the transcript holds only noise tags."""
    words = _TAGS.sub(" ", text or "")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in words):
        return ""
    return " ".join(words.split())
