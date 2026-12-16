#!/usr/bin/env python3
"""Run the OpenSkydive benchmark suite.

Default: headless synthetic/mock suite (see openskydive/benchmark.py).
--live: real X11 desktop tasks against xterm (needs DISPLAY, xdotool,
scrot and xterm — see tests/test_live_x11.py for the Xvfb recipe).
--live-wayland: real Wayland tasks under a wlroots compositor such as
headless sway (needs WAYLAND_DISPLAY, grim, wtype and foot on PATH).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openskydive.benchmark import (
    format_fallback_session_report, format_dexter_session_report,
    format_live_portal_http_session_report, format_live_report,
    format_live_session_report, format_live_x11_http_session_report,
    format_live_x11_session_report, format_reaction_report,
    format_realtime_session_report,
    format_report, format_scored_report, run_benchmark,
    run_fallback_session_benchmark,
    run_dexter_session_benchmark, run_live_benchmark,
    run_live_portal_http_session_benchmark, run_live_session_benchmark,
    run_live_wayland_benchmark, run_live_x11_http_session_benchmark,
    run_live_x11_session_benchmark, run_reaction_benchmark,
    run_realtime_session_benchmark, run_scored_benchmark,
)
from openskydive.frames import BackendUnavailable
from openskydive.providers import ProviderError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="run real X11 desktop tasks (DISPLAY + xdotool/scrot/xterm)")
    parser.add_argument("--live-wayland", action="store_true",
                        help="run real Wayland tasks (WAYLAND_DISPLAY + grim/wtype/foot)")
    parser.add_argument("--live-x11-session", action="store_true",
                        help="run live X11 AgentSession loop (DISPLAY + xdotool + xterm)")
    parser.add_argument("--live-x11-http-session", action="store_true",
                        help="run live X11 session driven by fixture HTTP provider")
    parser.add_argument("--dexter-session", action="store_true",
                        help="run AgentSession loop via DexterProvider + shipped bridge")
    parser.add_argument("--realtime-session", action="store_true",
                        help="run audio-step session via RealtimeAudioProvider (fake transport)")
    parser.add_argument("--fallback-session", action="store_true",
                        help="run AgentSession loop via FallbackProvider (failing primary, mock last)")
    parser.add_argument("--live-session", action="store_true",
                        help="run live portal AgentSession loop (full sway/portal stack)")
    parser.add_argument("--live-portal-http-session", action="store_true",
                        help="run live portal session driven by fixture HTTP provider")
    parser.add_argument("--reaction", action="store_true",
                        help="dot-reaction benchmark vs OpenAI eval-video targets (local pipeline)")
    parser.add_argument("--reaction-clicks", type=int, default=20,
                        help="reaction benchmark click count")
    parser.add_argument("--scored", action="store_true",
                        help="scored multi-step tasks (exact ordered sequences + per-step latency)")
    args = parser.parse_args()
    if args.scored:
        report = run_scored_benchmark()
        print(format_scored_report(report))
        return 0 if report["all_passed"] else 1
    if args.reaction:
        report = run_reaction_benchmark(clicks=args.reaction_clicks)
        print(format_reaction_report(report))
        return 0 if report["passed"] else 1
    if args.fallback_session:
        try:
            report = run_fallback_session_benchmark()
        except (BackendUnavailable, ProviderError) as exc:
            print(f"fallback session benchmark unavailable: {exc}")
            return 2
        print(format_fallback_session_report(report))
        return 0 if report["passed"] else 1
    if args.realtime_session:
        try:
            report = run_realtime_session_benchmark()
        except (BackendUnavailable, ProviderError) as exc:
            print(f"realtime session benchmark unavailable: {exc}")
            return 2
        print(format_realtime_session_report(report))
        return 0 if report["passed"] else 1
    if args.dexter_session:
        try:
            report = run_dexter_session_benchmark()
        except (BackendUnavailable, ProviderError) as exc:
            print(f"dexter session benchmark unavailable: {exc}")
            return 2
        print(format_dexter_session_report(report))
        return 0 if report["passed"] else 1
    if args.live_x11_http_session:
        try:
            report = run_live_x11_http_session_benchmark()
        except BackendUnavailable as exc:
            print(f"live X11 HTTP session benchmark unavailable: {exc}")
            return 2
        print(format_live_x11_http_session_report(report))
        return 0 if report["passed"] else 1
    if args.live_x11_session:
        try:
            report = run_live_x11_session_benchmark()
        except BackendUnavailable as exc:
            print(f"live X11 session benchmark unavailable: {exc}")
            return 2
        print(format_live_x11_session_report(report))
        return 0 if report["passed"] else 1
    if args.live_session:
        try:
            report = run_live_session_benchmark()
        except BackendUnavailable as exc:
            print(f"live session benchmark unavailable: {exc}")
            return 2
        print(format_live_session_report(report))
        return 0 if report["passed"] else 1
    if args.live_portal_http_session:
        try:
            report = run_live_portal_http_session_benchmark()
        except BackendUnavailable as exc:
            print(f"live portal HTTP session benchmark unavailable: {exc}")
            return 2
        print(format_live_portal_http_session_report(report))
        return 0 if report["passed"] else 1
    if args.live or args.live_wayland:
        runner = run_live_wayland_benchmark if args.live_wayland else run_live_benchmark
        try:
            report = runner()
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
