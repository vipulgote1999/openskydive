#!/usr/bin/env python3
"""Transcribe an audio file with the Hex CLI for OpenSkydive voice input.

Thin CLI wrapper around ``openskydive.hex_stt``: calls
``hex transcribe --json -- <audio>`` and prints only the transcript to
stdout. Uses the model selected in Hex by default (on this machine
Parakeet Unified English); ``--model`` / ``--language`` are passed
through. Works whether Hex's service is running (warm, roughly
0.05-0.38 s across samples) or stopped (cold, roughly 1 s; Hex starts
an embedded local API and loads the model). Timeout defaults to 30 s
and can be overridden with OPENSKYDIVE_HEX_TIMEOUT.

Examples:
  python3 scripts/hex_stt.py /tmp/speech.wav
  OPENSKYDIVE_STT_CMD="python3 $PWD/scripts/hex_stt.py {audio}"

Stdlib only. Audio is sent to the local Hex process only; no settings,
models, or history are changed by this wrapper.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openskydive import hex_stt  # noqa: E402

DEFAULT_TIMEOUT = hex_stt.DEFAULT_TIMEOUT
find_hex = hex_stt.find_hex
build_command = hex_stt.build_command
transcribe = hex_stt.transcribe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Transcribe a WAV/audio file with the Hex CLI and print "
                    "the transcript.")
    parser.add_argument("audio", help="audio/video file to transcribe")
    parser.add_argument("--model", default="",
                        help="Hex model id (default: Hex's selected model)")
    parser.add_argument("--language", default="",
                        help="language code such as en (default: model/Hex setting)")
    parser.add_argument("--hex", dest="hex_bin", default="",
                        help="path to the hex executable (default: HEX_BIN or PATH)")
    args = parser.parse_args(argv)
    try:
        text = transcribe(args.audio, hex_bin=args.hex_bin or None,
                          model=args.model, language=args.language)
    except RuntimeError as exc:
        print(f"hex_stt: {exc}", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
