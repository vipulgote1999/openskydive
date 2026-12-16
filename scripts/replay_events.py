#!/usr/bin/env python3
"""Replay an events-json recording (see --events-json) deterministically.

Usage: python3 scripts/replay_events.py <events.jsonl>
Exit 0 iff every recorded instruction replays with identical
executed/overlay actions on the synthetic+mock backend.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openskydive.replay import ReplayError, format_replay, replay_events


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: replay_events.py <events.jsonl>", file=sys.stderr)
        return 2
    if len(sys.argv) > 2:
        print(
            "replay failed: unexpected extra arguments "
            f"(expected 1 events file, got {len(sys.argv) - 1})",
            file=sys.stderr)
        print("usage: replay_events.py <events.jsonl>", file=sys.stderr)
        return 2
    try:
        results = replay_events(sys.argv[1])
    except ReplayError as exc:
        print(f"replay failed: {exc}", file=sys.stderr)
        return 2
    print(format_replay(results))
    return 0 if all(r["matched"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
