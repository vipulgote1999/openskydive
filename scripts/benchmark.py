#!/usr/bin/env python3
"""Run the local OpenSkydive benchmark suite (see openskydive/benchmark.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openskydive.benchmark import format_report, run_benchmark


def main() -> int:
    report = run_benchmark()
    print(format_report(report))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
