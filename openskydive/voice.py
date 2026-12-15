"""Voice in/out, pluggable (Skydive parity F2).

Realtime audio-token streaming into a frontier model (OpenAI's design)
is provider-dependent and out of scope; OpenSkydive instead accepts any
external speech-to-text command (whisper.cpp, vosk, a hosted STT CLI…)
via ``OPENSKYDIVE_STT_CMD`` and any text-to-speech binary
(``espeak``/``spd-say``/``flite``). Missing tools degrade to silent
text events — voice problems never crash a session. Audio itself is
never recorded or retained by OpenSkydive (F12).
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess


class NullSpeechOutput:
    name = "null"

    def __init__(self):
        self.spoken: list[str] = []  # text only, never audio

    def speak(self, text: str) -> bool:
        self.spoken.append(text)
        return False  # nothing audible, but the text event is kept by the session


class CommandSpeechOutput:
    name = "command-tts"

    def __init__(self, argv: list[str]):
        self.argv = argv

    @classmethod
    def discover(cls) -> "CommandSpeechOutput | None":
        for tool, tmpl in (("espeak", ["espeak", "{text}"]),
                           ("spd-say", ["spd-say", "{text}"]),
                           ("flite", ["flite", "-t", "{text}", "-o", "/dev/null"])):
            if shutil.which(tool):
                return cls(tmpl)
        return None

    def speak(self, text: str) -> bool:
        argv = [a.replace("{text}", text) for a in self.argv]
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=15)
            return True
        except Exception:
            return False


def resolve_speech_output():
    out = CommandSpeechOutput.discover()
    if out is not None:
        return out, f"speech output via {out.argv[0]}"
    return NullSpeechOutput(), "speech output unavailable (no espeak/spd-say/flite); text events only"


class NullSpeechInput:
    name = "null"

    def transcribe(self) -> str | None:
        return None


class CommandSpeechInput:
    """Runs an external STT command; its stdout is the transcript."""

    name = "command-stt"

    def __init__(self, argv: list[str]):
        self.argv = argv

    def transcribe(self) -> str | None:
        try:
            r = subprocess.run(self.argv, capture_output=True, text=True,
                               timeout=60, check=False)
        except Exception:
            return None
        text = (r.stdout or "").strip()
        return text or None


def resolve_speech_input():
    cmd = os.environ.get("OPENSKYDIVE_STT_CMD", "").strip()
    if cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if argv:
            return CommandSpeechInput(argv), f"speech input via OPENSKYDIVE_STT_CMD ({argv[0]})"
    return NullSpeechInput(), ("speech input unavailable (set OPENSKYDIVE_STT_CMD "
                               "to your STT command, e.g. whisper-cli); text input still works")
