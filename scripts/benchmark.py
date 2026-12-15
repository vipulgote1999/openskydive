#!/usr/bin/env python3
"""Run the OpenSkydive benchmark suite.

Default: headless synthetic/mock suite (see openskydive/benchmark.py).
--live: real X11 desktop tasks against xterm (needs DISPLAY, xdotool,
scrot and xterm — see tests/test_live_x11.py for the Xvfb recipe).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openskydive.benchmark import (
    format_live_report, format_report, run_benchmark, run_live_benchmark,
)
from openskydive.frames import BackendUnavailable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="run real X11 desktop tasks (DISPLAY + xdotool/scrot/xterm)")
    args = parser.parse_args()
    if args.live:
        try:
            report = run_live_benchmark()
        except BackendUnavailable as exc:
            print(f"live benchmark unavailable: {exc}")
            return 2
        print(format_live_report(report))
        return 0 if report["all_passed"] else 1
    report = run_benchmark()
    print(format_report(report))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
