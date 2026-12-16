"""OpenSkydive command-line interface.

Examples (Linux, built from source — stdlib only)::

    python -m openskydive --demo
    python -m openskydive --instruction "open editor, circle the save button and type hello"
    OPENAI_API_KEY=... python -m openskydive --backend openai-compatible --instruction "click Apply"
    python -m openskydive            # interactive REPL (text/voice commands)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import sys
from pathlib import Path

from .frames import BackendUnavailable, resolve_frame_source
from .input_backends import resolve_input_backend
from .overlay import resolve_overlay
from .globalkey import start_global_watcher, start_listen_watcher, start_toggle_watcher
from .keywatch import KeyWatcher
from .providers import ProviderError, resolve_provider
from .redact import redact
from .safety import (
    SafetyGuard, allowing_confirmer, denying_confirmer, interactive_confirmer,
)
from .session import AgentSession, EscEscDetector, SessionConfig
from .voice import (
    audio_segments, is_actionable_partial, resolve_audio_chunk_source,
    resolve_speech_input,
    resolve_speech_output, resolve_speech_stream, tapped_chunks,
)

# Speed tiers (F13 local analogue): Skydive's Default/Fastest draw on
# ChatGPT plan allowances; OpenSkydive is BYOK/mock, so a tier here only
# presets the frame rate and bounds plan hangs more tightly. Tier does
# not change model latency — that is the provider's. Usage limits are
# enforced separately via --usage-limit-s (session metering).
TIERS = {
    "default": {"fps": 5.0, "provider_timeout_s": None},
    "fastest": {"fps": 15.0, "provider_timeout_s": 10.0},
}


def build_session(args):
    notices: list[str] = []
    idle_s = getattr(args, "idle_unload_s", None)
    if idle_s is not None:
        from .server_lifecycle import configure
        configure(idle_s)
    frame_source, note = resolve_frame_source(args.display_backend)
    notices.append(f"frames: {note}")
    input_kind = ("wayland" if args.display_backend == "portal"
                  else args.display_backend)
    input_backend, note = resolve_input_backend(input_kind)
    notices.append(f"input: {note}")
    provider, note = resolve_provider(args.backend)
    notices.append(f"provider: {note}")
    decider_raw = getattr(args, "decider", None)
    if decider_raw is None:
        decider_raw = os.environ.get("OPENSKYDIVE_DECIDER", "off")
    decider_spec = decider_raw.strip()
    if decider_spec == "":
        raise ValueError("decider spec must not be empty (use 'off' to disable)")
    decider = None
    if decider_spec.lower() != "off":
        from .decide import resolve_decider
        decider = resolve_decider(decider_spec)
        notices.append(
            f"decider: {getattr(decider, 'backend', None) or getattr(decider, 'name', decider_spec)}")
    verify_raw = getattr(args, "verify", None)
    if verify_raw is None:
        verify_raw = os.environ.get("OPENSKYDIVE_VERIFIER", "off")
    verify_spec = verify_raw.strip()
    if verify_spec == "":
        raise ValueError("verifier spec must not be empty (use 'off' to disable)")
    verifier = None
    if verify_spec.lower() != "off":
        from .verify import resolve_verifier
        verifier = resolve_verifier(verify_spec)
        if verifier is not None:
            notices.append(
                f"verifier: {getattr(verifier, 'backend', None) or getattr(verifier, 'name', verify_spec)}")
    max_re_raw = getattr(args, "max_re_verifications", 2)
    max_re_verifications = (2 if max_re_raw is None
                            else max(0, int(max_re_raw)))
    if getattr(args, "model", None) and hasattr(provider, "model"):
        provider.model = args.model
    if getattr(args, "base_url", None) and hasattr(provider, "base_url"):
        provider.base_url = args.base_url.rstrip("/")

    confirmer = denying_confirmer
    if args.auto_confirm_risky:
        confirmer = allowing_confirmer
        notices.append("WARNING: --auto-confirm-risky: risky actions will not prompt")
    elif sys.stdin.isatty():
        confirmer = interactive_confirmer()

    # placeholder overlay first so the Tk stop button can stop the session
    holder = {}
    overlay, note = resolve_overlay(
        args.overlay, on_stop=lambda: holder.get("session") and holder["session"].stop())
    notices.append(f"overlay: {note}")
    speech_output, note = resolve_speech_output()
    notices.append(note)
    speech_input, note = resolve_speech_input()
    notices.append(note)

    tier_name = getattr(args, "tier", None) or "default"
    tier = TIERS[tier_name]
    fps = args.fps if getattr(args, "fps", None) is not None else tier["fps"]
    provider_timeout_s = (args.provider_timeout_s
                          if getattr(args, "provider_timeout_s", None) is not None
                          else tier["provider_timeout_s"])
    notices.append(f"tier: {tier_name} (fps={fps:g})")
    config = SessionConfig(
        fps=fps, cursor_speed=args.cursor_speed,
        stream_frames=max(1, int(getattr(args, "stream_frames", 8))),
        retain_frames=args.retain_frames,
        output_dir=Path(args.output_dir),
        takeover_pause_timeout=args.takeover_timeout,
        max_seconds=args.max_seconds,
        provider_timeout_s=provider_timeout_s,
        usage_limit_s=getattr(args, "usage_limit_s", None),
        interruptible_plans=getattr(args, "interruptible_plans", True),
        announce_actions=args.announce,
        mode=getattr(args, "mode", "drive") or "drive",
        instant_commands=getattr(args, "instant_commands", True),
        decider=decider,
        verifier=verifier,
        max_re_verifications=max_re_verifications,
        confirm_via_ui=bool(
            getattr(args, "gui", False)
            and getattr(args, "gui_backend", "web") == "web"
            and not getattr(args, "auto_confirm_risky", False)),
    )
    mode = config.mode
    if mode != "drive":
        notice = {
            "dry-run": "mode: dry-run (previews actions, sends no desktop input)",
            "guide": "mode: guide (annotates and speaks only; acting commands refused)",
        }.get(mode)
        if notice:
            notices.append(notice)
    session = AgentSession(frame_source, input_backend, provider,
                           guard=SafetyGuard(confirmer), overlay=overlay,
                           speech_output=speech_output, config=config)
    holder["session"] = session
    return session, speech_input, notices


def _print_result(result, out=None) -> None:
    out = out or sys.stdout
    print(f"[{result.input_mode}] {result.instruction}", file=out)
    for ev in result.events:
        line = f"  {ev.kind}"
        if ev.action:
            line += f" {ev.action}"
        if ev.text:
            line += f" — {ev.text}"
        print(line, file=out)
    print(f"  => planned={result.planned} executed={len(result.executed)} "
          + (f"dry_run={len(result.would_execute)} "
             if getattr(result, "would_execute", None) else "")
          + f"blocked={len(result.blocked)} denied={len(result.denied)} "
          f"stopped_by={result.stopped_by or '-'} "
          f"frames={result.frames_consumed}/{result.frames_produced}", file=out)


def _run_instruction(session, instruction: str, mode: str, global_esc: bool = True,
                       inbox=None, toggle_shortcut: bool = False,
                       listen_shortcut: bool = False, listen_ptt: bool = False):
    """Run one instruction with the Esc-Esc key watcher live on a TTY.

    The watcher thread owns stdin only for the duration of the run
    (raw mode on a real terminal, restored afterwards); the REPL/main
    thread is busy in the session loop meanwhile. Non-TTY stdin runs
    unwatched (stop still works via overlay button / session API).

    With listen_shortcut/listen_ptt, the Ctrl+Space listen watcher
    (toggle / push-to-talk) also lives for the duration of the run;
    toggling listening on/off mid-run is persistent session state,
    so ending the run (and its watcher) does not by itself
    clear a toggled-on listening indicator."""
    watcher = KeyWatcher(session, fd=0, inbox=inbox)
    started = False
    grabber = start_global_watcher(session) if global_esc else None
    toggler = start_toggle_watcher(session) if toggle_shortcut else None
    listener = None
    if listen_shortcut or listen_ptt:
        listener = start_listen_watcher(
            session, mode="ptt" if listen_ptt else "toggle")
    # Lines typed while the task runs steer it between steps (F3);
    # unclaimed leftovers remain queued for the REPL afterwards.
    prev_inbox = getattr(session, "steer_inbox", None)
    if inbox is not None:
        session.steer_inbox = inbox
    try:
        if sys.stdin.isatty():
            started = watcher.start_watching()
        return session.run_instruction(instruction, input_mode=mode)
    finally:
        if inbox is not None:
            session.steer_inbox = prev_inbox
        if started:
            watcher.stop_watching()
        if grabber is not None:
            grabber.stop_watching()
        if toggler is not None:
            toggler.stop_watching()
        if listener is not None:
            listener.stop_watching()


def _write_events_json(path, results) -> None:
    """Opt-in events export: text/timing/action records only — never
    frame pixels or audio (privacy-by-default preserved)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w") as fh:
        for idx, result in enumerate(results):
            if result is None:
                continue
            for ev in result.events:
                fh.write(json.dumps({
                    "kind": ev.kind, "text": ev.text, "action": ev.action,
                    "action_args": ev.args,
                    "ts": ev.ts, "instruction": result.instruction,
                    "input_mode": result.input_mode,
                    "result_index": idx}) + "\n")


def _set_listening(session, level) -> None:
    """Update the session's listening level and notify the overlay
    (when it supports the realtime listening indicator).

    Delegates to the session's own _set_listening when available so
    there is a single notify path; a clear (None) while the session
    is in persistent-listening mode restores the idle 0.0 level
    instead — only stop_listening()/stop() may clear it for real."""
    if level is None and getattr(session, "listening_active", False):
        level = 0.0
    session_setter = getattr(session, "_set_listening", None)
    if callable(session_setter):
        session_setter(level)
        return
    session.listening_level = level
    setter = getattr(getattr(session, "overlay", None), "set_listening", None)
    if setter is not None:
        setter(level)


def _valid_probability(value) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and 0.0 <= float(value) <= 1.0
    )


def _addressed_to_agent(session, text: str, cache: dict | None = None) -> bool:
    """Optional fast decision check for voice transcripts.

    Asks the configured decider for both ``addressed_to_agent`` and
    ``intent_complete`` in one call.  Returns True when no decider is
    configured (legacy behavior) or both probabilities are valid and
    >= 0.5; a valid low probability blocks the partial.  Missing, malformed
    or out-of-range answers and decider exceptions fail open so a flaky
    decider never swallows a request, and failures are never cached.

    When ``cache`` is provided, a successful complete verdict is memoized
    under the exact ``text`` key so repeated identical partials do not
    re-call the decider within an utterance.
    """
    if cache is not None and text in cache:
        return bool(cache[text])
    decider = getattr(getattr(session, "config", None), "decider", None)
    if decider is None or not text:
        return True
    try:
        import asyncio
        from .decide import addressed_to_agent, intent_complete
        answers = asyncio.run(decider.decide(
            [addressed_to_agent(), intent_complete()], text=text,
            state={"mode": getattr(session.config, "mode", "drive")}))
        if isinstance(answers, (str, bytes, bytearray)) or answers is None:
            normalized = []
        elif isinstance(answers, list):
            normalized = answers
        else:
            try:
                normalized = list(answers)
            except TypeError:
                normalized = []
        values = {}
        duplicates = []
        for answer in normalized:
            name = getattr(answer, "name", None)
            if name in ("addressed_to_agent", "intent_complete"):
                if name in values:
                    if name not in duplicates:
                        duplicates.append(name)
                else:
                    values[name] = getattr(answer, "probability", None)
        problems = []
        for name in ("addressed_to_agent", "intent_complete"):
            if name in duplicates:
                problems.append(f"duplicate answer for {name!r}")
            elif name not in values:
                problems.append(f"missing answer for {name!r}")
            elif not _valid_probability(values[name]):
                problems.append(f"invalid probability for {name!r}")
        if problems:
            detail = redact("; ".join(problems))
            print(f"openskydive: decider check failed ({detail}); "
                  "allowing voice request", file=sys.stderr)
            return True
        verdict = (float(values["addressed_to_agent"]) >= 0.5
                   and float(values["intent_complete"]) >= 0.5)
        if cache is not None:
            cache[text] = verdict
        return verdict
    except Exception as exc:
        detail = redact(f"{type(exc).__name__}: {exc}")
        print(f"openskydive: decider check failed ({detail}); "
              "allowing voice request", file=sys.stderr)
        return True


def _run_voice_stream(session, stream, global_esc: bool = True,
                      toggle_shortcut: bool = False,
                      listen_shortcut: bool = False, listen_ptt: bool = False):
    """Early action (F3): each NEW actionable partial executes one
    further lookahead step (max_steps=1 per new partial) while the
    stream continues; when it ends, continue with the final
    transcript via the normal closed loop if it adds anything new.
    Returns (partial_results, final_result)."""
    partial_results = []
    final_result = None
    last_acted = ""
    decision_cache: dict[str, bool] = {}
    stream.start()
    try:
        while True:
            partial = stream.next_partial(timeout=30)
            if partial is None:
                break
            _set_listening(session, 0.6)
            if (partial != last_acted and is_actionable_partial(partial)
                    and _addressed_to_agent(session, partial, decision_cache)):
                last_acted = partial
                saved = session.config.max_steps
                session.config.max_steps = 1
                try:
                    result = _run_instruction(
                        session, partial, "voice-partial", global_esc,
                        toggle_shortcut=toggle_shortcut,
                        listen_shortcut=listen_shortcut,
                        listen_ptt=listen_ptt)
                finally:
                    session.config.max_steps = saved
                partial_results.append(result)
                _print_result(result)
    finally:
        stream.close()
        _set_listening(session, None)
    final = stream.last_partial or last_acted
    if (final and final != last_acted
            and _addressed_to_agent(session, final, decision_cache)):
        final_result = _run_instruction(session, final, "voice", global_esc,
                                   toggle_shortcut=toggle_shortcut,
                                   listen_shortcut=listen_shortcut,
                                   listen_ptt=listen_ptt)
        _print_result(final_result)
    elif (final and not partial_results
          and _addressed_to_agent(session, final, decision_cache)):
        final_result = _run_instruction(session, final, "voice", global_esc,
                                   toggle_shortcut=toggle_shortcut,
                                   listen_shortcut=listen_shortcut,
                                   listen_ptt=listen_ptt)
        _print_result(final_result)
    return partial_results, final_result


def _run_voice_audio_stream(session, source, seg_bytes: int,
                              max_seconds=None, listen_shortcut: bool = False,
                              listen_ptt: bool = False):
    """Realtime audio loop: one guarded audio step per segment.

    ``source`` is an already-started chunk source (``chunks()`` tapped
    for the listening level, then segmented). Returns the list of
    SessionResults for segments actually sent.

    Listening gating: a segment is SENT to run_audio_instruction
    only while ``session.listening_active``; segments arriving
    while inactive are dropped (but consumed). With a listen
    shortcut, the Ctrl+Space watcher lives for the loop's duration
    and its callback (start/stop_listening) is what flips the gate
    — toggling off mid-loop clears the pill immediately via that
    callback, and the level tap below stops forwarding so the pill
    cannot relight. Without any shortcut flag the legacy behaviour
    is kept: listening is held active for the whole loop (so the
    pill now survives between steps) and every segment is sent.
    The loop ending (stream end / idle / interrupt / max-seconds)
    is the close that ends persistent listening for this stream.
    """
    import time as _time

    listen_enabled = bool(listen_shortcut or listen_ptt)
    listener = None
    if listen_enabled:
        listener = start_listen_watcher(
            session, mode="ptt" if listen_ptt else "toggle")
    elif getattr(session, "start_listening", None) is not None:
        session.start_listening()

    def _tap(level):
        # While a shortcut gates listening, taps only forward to
        # the pill while active; while inactive they must not
        # relight a pill the toggle just cleared.
        if listen_enabled and not getattr(session, "listening_active", False):
            return
        _set_listening(session, level)

    def _active() -> bool:
        active = getattr(session, "listening_active", None)
        if active is not None:
            return bool(active)
        return not listen_enabled

    results = []
    started = _time.monotonic()
    try:
        try:
            for seg in audio_segments(
                    tapped_chunks(source.chunks(), _tap), seg_bytes):
                if not _active():
                    continue  # dropped: toggled off (or stopped)
                r = session.run_audio_instruction(seg)
                results.append(r)
                acts = "; ".join(getattr(r, "executed", []) or [])
                idx = len(results)
                print(f"audio segment {idx}: {r.stopped_by or 'ok'}"
                      + (f" [{acts}]" if acts else ""))
                if (max_seconds
                        and _time.monotonic() - started >= max_seconds):
                    break
        except queue.Empty:
            print("(audio stream idle; stopping)")
        except KeyboardInterrupt:
            print("(audio stream interrupted; stopping)")
    finally:
        if listener is not None:
            listener.stop_watching()
        stop_listening = getattr(session, "stop_listening", None)
        if stop_listening is not None:
            stop_listening()
        else:
            _set_listening(session, None)
    return results


def run_demo(args) -> int:
    print("OpenSkydive demo — headless synthetic desktop, mock provider, no API key.")
    demo_args = argparse.Namespace(**{**vars(args),
                                      "display_backend": "synthetic",
                                      "backend": "mock", "overlay": "headless",
                                      "takeover_timeout": (0.15 if args.takeover_timeout is None
                                                           else args.takeover_timeout)})
    session, _, notices = build_session(demo_args)
    for n in notices:
        print(f"  ({n})")

    r1 = session.run_instruction(
        "open editor, circle the save button and type hello", input_mode="text")
    _print_result(r1)
    ok = bool(r1.executed)

    print("\nVoice-mode instruction (simulated transcript, same session):")
    r2 = session.run_instruction("click at 42,77", input_mode="voice")
    _print_result(r2)
    ok = ok and bool(r2.executed)

    print("\nRisky action without confirmation (must be denied):")
    r3 = session.run_instruction("send message: hello from demo", input_mode="text")
    _print_result(r3)
    ok = ok and len(r3.denied) == 1 and not r3.executed

    print("\nUser takeover (simulated mouse grab, must pause/stop):")
    if hasattr(session.input_backend, "simulate_user_move"):
        session.input_backend.simulate_user_move(5, 5)
    r4 = session.run_instruction("click at 10,10", input_mode="text")
    _print_result(r4)
    ok = ok and r4.stopped_by == "takeover"
    session.resume()

    print("\nEsc-Esc stop detector:")
    det = EscEscDetector()
    hit1 = det.feed("Escape", now=100.0)
    hit2 = det.feed("Escape", now=100.3)
    print(f"  first Esc -> {hit1}, second Esc within 0.8s -> {hit2}")
    ok = ok and hit2 and not hit1

    print("\nDEMO " + ("OK" if ok else "FAILED"))
    return 0 if ok else 1


def run_repl(args, session, speech_input) -> int:
    print("OpenSkydive REPL. Type an instruction, or: /voice /stop /resume "
          "/speed <0.1-10> /demo /quit (Esc Esc also stops; lines typed "
          "while a task runs steer it mid-task).")
    inbox: queue.Queue = queue.Queue()
    repl_results = []
    while True:
        try:
            if not inbox.empty():
                line = inbox.get_nowait()
                print(f"(queued) {line}")
            else:
                line = input("openskydive> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line == "/quit":
            return 0
        if line == "/stop":
            session.stop(); print("stopped"); continue
        if line == "/resume":
            session.resume(); print("resumed"); continue
        if line == "/demo":
            return run_demo(args)
        if line.startswith("/overlay"):
            bg = fg = None
            size = None
            for part in line.split()[1:]:
                if "=" not in part:
                    continue
                key, val = part.split("=", 1)
                if key == "bg":
                    bg = val
                elif key == "fg":
                    fg = val
                elif key == "size" and val.isdigit():
                    size = int(val)
            setter = getattr(session.overlay, "set_style", None)
            if setter is None:
                print("overlay does not support styling")
            else:
                try:
                    setter(bg=bg, fg=fg, font_size=size)
                    print(f"overlay style applied: bg={bg} fg={fg} size={size}")
                except ValueError as exc:
                    print(f"overlay style rejected: {exc}")
            continue
        if line.startswith("/speed"):
            try:
                session.set_cursor_speed(float(line.split()[1]))
                print(f"cursor speed = {session.config.cursor_speed}")
            except (IndexError, ValueError) as exc:
                print(f"usage: /speed <0.1-10> ({exc})")
            continue
        mode = "text"
        if line == "/voice":
            _set_listening(session, 0.3)
            try:
                transcript = speech_input.transcribe()
            finally:
                _set_listening(session, None)
            if not transcript:
                print("voice: no transcript available (configure OPENSKYDIVE_STT_CMD); "
                      "type the instruction instead")
                continue
            line, mode = transcript, "voice"
        session.resume()
        result = _run_instruction(session, line, mode, args.global_esc, inbox=inbox,
                                      toggle_shortcut=getattr(args, "toggle_shortcut", False),
                                      listen_shortcut=getattr(args, "listen_shortcut", False),
                                      listen_ptt=getattr(args, "listen_ptt", False))
        _print_result(result)
        repl_results.append(result)
        if getattr(args, "events_json", None):
            _write_events_json(args.events_json, repl_results)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="openskydive",
        description="OpenSkydive — clean-room Linux computer-use interface "
                    "(digital twin of OpenAI Skydive's published spec). "
                    "Not affiliated with OpenAI.")
    p.add_argument("--demo", action="store_true", help="headless end-to-end demo")
    p.add_argument("--gui", action="store_true",
                   help="open the control UI (web flight deck by default; "
                        "instruction entry, live conversation, Run/Stop, cursor speed)")
    p.add_argument("--gui-backend", choices=["web", "tk"], default="web",
                   help="control UI implementation for --gui: web (local "
                        "React flight deck served on 127.0.0.1, default) or "
                        "tk (legacy Tk panel)")
    p.add_argument("--instruction", help="run one instruction and exit")
    p.add_argument("--backend", default="auto",
                   choices=["auto", "mock", "dexter", "d1-omni", "hybrid", "planned", "openai-compatible", "fallback", "realtime-audio"])
    p.add_argument("--display-backend", default="auto",
                   choices=["auto", "synthetic", "x11", "wayland", "portal"])
    p.add_argument("--overlay", default="auto", choices=["auto", "headless", "tk"])
    p.add_argument("--fps", type=float, default=None,
                   help="frame-stream fps (default: tier preset — 5 default tier, 15 fastest)")
    p.add_argument("--tier", default="default", choices=list(TIERS),
                   help="speed tier preset for fps/provider timeout (local analogue of Skydive Default/Fastest)")
    p.add_argument("--usage-limit-s", type=float, default=None,
                   help="cumulative session seconds budget across instructions; stops with reason 'usage-limit' when exhausted")
    p.add_argument("--stream-frames", type=int, default=8,
                   help="recent frames sent per plan_stream call (1=latest only, default 8; more frames = slower live-model calls)")
    p.add_argument("--cursor-speed", type=float, default=1.0)
    p.add_argument("--mode", choices=["drive", "dry-run", "guide"],
                   default="drive",
                   help="control mode: drive (real input), dry-run (preview "
                        "actions only, no desktop input) or guide (annotations "
                        "and speech only; acting commands refused)")
    p.add_argument("--instant-commands", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="match simple commands (scroll, click, type, open, "
                        "press keys, again) locally without a model call "
                        "(default on)")
    p.add_argument("--decider", default=None,
                   help="optional fast decision backend for voice addressing "
                        "checks: off|local|openai-compatible[:model]|ollaya[:model] "
                        "(default: OPENSKYDIVE_DECIDER or off)")
    p.add_argument("--verify", dest="verify", default=None,
                   help="task-completion verifier: off|heuristic|local|openai-compatible[:model] (default: OPENSKYDIVE_VERIFIER or off)")
    p.add_argument("--max-re-verifications", type=int, default=2,
                   help="planner retries after a failed completion verification (default 2; 0 = one attempt)")
    p.add_argument("--model", help="override provider model (OpenAI-compatible)")
    p.add_argument("--base-url", help="override provider base URL")
    p.add_argument("--global-esc", action=argparse.BooleanOptionalAction, default=True,
                   help="global unfocused Esc-Esc stop via X11 root grab (default on; "
                        "best-effort, needs DISPLAY)")
    p.add_argument("--toggle-shortcut", action="store_true",
                   help="global Ctrl+Shift+O toggles the session stop while an instruction runs (X11, best-effort)")
    p.add_argument("--listen-shortcut", action="store_true",
                   help="global Ctrl+Space toggles persistent listening while an instruction/audio loop runs: "
                        "press to start (pill stays until toggled off / session stopped / closed), press again to stop "
                        "(X11, best-effort; in --voice-audio-stream segments are only sent while listening)")
    p.add_argument("--listen-ptt", action="store_true",
                   help="push-to-talk variant of --listen-shortcut: global Ctrl+Space starts listening on press "
                        "and stops it on release (X11 Sync grab with immediate replay-before-callback + key-state polling; best-effort)")
    p.add_argument("--voice-stream", action="store_true",
                   help="streaming STT (OPENSKYDIVE_STT_STREAM_CMD): "
                        "act on the first actionable partial, then continue on the final")
    p.add_argument("--voice-audio-stream", action="store_true",
                   help="streaming audio chunks (OPENSKYDIVE_RECORD_STREAM_CMD) "
                        "via realtime-audio provider: one guarded audio step "
                        "per audio segment (realtime loop; fresh frame each)")
    p.add_argument("--voice-audio-segment-s", type=float, default=3.0,
                   help="audio segment length in seconds for "
                        "--voice-audio-stream (16 kHz s16 mono assumed); "
                        "each segment is one realtime audio step")
    p.add_argument("--voice", action="store_true",
                   help="take the instruction from speech input (OPENSKYDIVE_STT_CMD)")
    p.add_argument("--auto-confirm-risky", action="store_true",
                   help="do not prompt before risky actions (explicit opt-in)")
    p.add_argument("--retain-frames", action="store_true",
                   help="opt-in: write captured frames to --output-dir (OFF by default)")
    p.add_argument("--output-dir", default="frames")
    p.add_argument("--takeover-timeout", type=float, default=None,
                   help="seconds to wait after user takeover before aborting (default: wait for resume)")
    p.add_argument("--max-seconds", type=float, default=None,
                   help="per-instruction wall-clock budget; stops with reason 'deadline'")
    p.add_argument("--idle-unload-s", type=float, default=None,
                   help="seconds of app inactivity before the local Dexter model "
                        "is unloaded from memory (default 60; 0 disables; "
                        "env OPENSKYDIVE_IDLE_UNLOAD_S)")
    p.add_argument("--provider-timeout-s", type=float, default=None,
                   help="per-plan-call timeout; stops with reason 'provider-timeout' if a backend hangs")
    p.add_argument("--interruptible-plans", action=argparse.BooleanOptionalAction, default=True,
                   help="run plan calls on a thread so a queued steer can abandon a slow plan mid-flight (default on; --no-interruptible-plans restores direct synchronous calls)")
    p.add_argument("--announce", action="store_true",
                   help="speak each executed action (hands-free; needs a TTS tool, else text-only events)")
    p.add_argument("--events-json", default=None,
                   help="opt-in: write text/timing event records (JSONL, no frames) to this file")
    args = p.parse_args(argv)

    if getattr(args, "gui", False) and args.overlay == "auto":
        # The control window is its own Tk root; avoid a second Tk
        # interpreter from the overlay by defaulting it to headless.
        args.overlay = "headless"

    if args.demo:
        return run_demo(args)

    try:
        session, speech_input, notices = build_session(args)
    except (BackendUnavailable, ProviderError, ValueError) as exc:
        print(f"openskydive: {exc}", file=sys.stderr)
        return 2
    for n in notices:
        print(f"({n})")

    if getattr(args, "gui", False):
        listen_mode = "ptt" if getattr(args, "listen_ptt", False) else "toggle"
        try:
            if getattr(args, "gui_backend", "web") == "tk":
                from .gui import run_gui
                run_gui(session, listen_mode=listen_mode)
            else:
                from .webui import run_web_gui
                run_web_gui(session, listen_mode=listen_mode)
        except (BackendUnavailable, ProviderError, ValueError) as exc:
            print(f"openskydive: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.voice_audio_stream:
        source, note = resolve_audio_chunk_source()
        print(f"(audio stream: {note})")
        if source is None:
            return 2
        if not source.start():
            print(f"openskydive: audio chunk source failed to start: "
                  f"{source.error}", file=sys.stderr)
            return 2
        # Realtime loop: one guarded audio step per segment against a
        # fresh frame (speak -> act -> re-perceive), until the recorder
        # ends, goes idle 30 s, or --max-seconds elapses. A finite
        # recorder clip yields its segments back-to-back (single-use).
        # With --listen-shortcut/--listen-ptt the Ctrl+Space watcher
        # gates sending (see _run_voice_audio_stream).
        seg_bytes = max(1, int(16000 * 2 * args.voice_audio_segment_s))
        try:
            results = _run_voice_audio_stream(
                session, source, seg_bytes,
                max_seconds=args.max_seconds,
                listen_shortcut=getattr(args, "listen_shortcut", False),
                listen_ptt=getattr(args, "listen_ptt", False))
        finally:
            source.close()
        if args.events_json:
            _write_events_json(args.events_json, results)
        return 0 if any(r.executed for r in results) else 1
    if args.voice_stream:
        stream, note = resolve_speech_stream()
        print(f"(voice stream: {note})")
        if stream is None:
            return 2
        partial_results, final_result = _run_voice_stream(
            session, stream, args.global_esc,
            toggle_shortcut=getattr(args, "toggle_shortcut", False),
            listen_shortcut=getattr(args, "listen_shortcut", False),
            listen_ptt=getattr(args, "listen_ptt", False))
        if args.events_json:
            _write_events_json(args.events_json,
                               [*partial_results, final_result])
        return 0 if any(r and r.executed
                        for r in (*partial_results, final_result)) else 1

    if args.instruction or args.voice:
        instruction, mode = args.instruction or "", "text"
        if args.voice:
            _set_listening(session, 0.3)
            try:
                transcript = speech_input.transcribe()
            finally:
                _set_listening(session, None)
            if transcript:
                instruction, mode = transcript, "voice"
            else:
                print("(voice: no transcript; falling back to --instruction text)")
        if not instruction:
            print("openskydive: no instruction (use --instruction, --voice, or run interactively)",
                  file=sys.stderr)
            return 2
        result = _run_instruction(session, instruction, mode, args.global_esc,
                                      toggle_shortcut=getattr(args, "toggle_shortcut", False),
                                      listen_shortcut=getattr(args, "listen_shortcut", False),
                                      listen_ptt=getattr(args, "listen_ptt", False))
        _print_result(result)
        if args.events_json:
            _write_events_json(args.events_json, [result])
        return 0

    if not sys.stdin.isatty():
        p.print_help(sys.stderr)
        return 2
    return run_repl(args, session, speech_input)
