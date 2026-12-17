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
import logging
import math
import os
import queue
import sys
from pathlib import Path

from . import __version__
from . import logging_utils as _logging_utils
from .cursor_overlay import create_cursor_overlay, resolve_cursor_overlay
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
from .session import AgentSession, EscEscDetector, SessionConfig, SessionResult
from .voice import (
    audio_segments, is_actionable_partial, is_stop_utterance,
    resolve_audio_chunk_source,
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


_DEFAULT_CURSOR_FACTORY = create_cursor_overlay
_DEFAULT_RESOLVE_CURSOR_OVERLAY = resolve_cursor_overlay

_CURSOR_DISABLED_ENV = {"0", "false", "off", "no", "disable", "disabled"}
_CURSOR_ENABLED_ENV = {"1", "true", "on", "yes", "enable", "enabled"}
_CURSOR_RENDERER_ENV = {"x11", "system", "tk", "headless"}


def _cli_log(type_, event, data=None, *, level=logging.INFO) -> None:
    try:
        if _logging_utils.get_logging_state() is None:
            return
        _logging_utils.log_event(
            type_, event, data or {}, level=level, component="cli")
    except Exception:
        pass


def _init_cli_logging(args, argv=None):
    """Configure structured logging for a CLI run.

    In production this always configures rotating logs under --log-dir /
    OPENSKYDIVE_LOG_DIR / ~/.local/state/openskydive/logs. Under a unittest
    process it stays side-effect free (no user-home pollution) unless a log
    directory was explicitly requested via --log-dir or OPENSKYDIVE_LOG_DIR.
    """
    env = os.environ
    explicit_dir = (
        getattr(args, "log_dir", None) is not None
        or bool(str(env.get("OPENSKYDIVE_LOG_DIR") or "").strip())
    )
    if "unittest" in sys.modules and not explicit_dir:
        try:
            _logging_utils.install_exception_hooks()
        except Exception:
            pass
        return None
    argv_list = list(argv) if argv is not None else list(sys.argv[1:])
    state = None
    try:
        state = _logging_utils.configure_logging(
            log_dir=getattr(args, "log_dir", None),
            level=getattr(args, "log_level", None) or "DEBUG",
            log_bodies=getattr(args, "log_bodies", None),
            argv=argv_list,
        )
    except Exception:
        state = None
    try:
        _logging_utils.install_exception_hooks()
    except Exception:
        pass
    if state is not None and state.enabled:
        try:
            print(f"(logs: {state.text_path} — tail -f {state.text_path}; "
                  f"events: {state.jsonl_path})")
        except Exception:
            pass
        try:
            redacted_argv = []
            for item in argv_list:
                try:
                    redacted_argv.append(_logging_utils.redact(str(item)))
                except Exception:
                    redacted_argv.append(str(item))
            _cli_log("lifecycle", "startup", {
                "version": __version__,
                "python": sys.version.split()[0],
                "argv": redacted_argv,
                "cwd": os.getcwd(),
                "log_dir": str(state.log_dir),
                "text_log": str(state.text_path),
                "jsonl_log": str(state.jsonl_path),
                "log_bodies": bool(state.bodies),
            })
        except Exception:
            pass
    return state


def _safe_log_name(obj) -> str:
    if obj is None:
        return ""
    try:
        return str(getattr(obj, "name", None)
                   or getattr(obj, "backend", None)
                   or type(obj).__name__)
    except Exception:
        return type(obj).__name__


def _log_notices(session, notices) -> None:
    """Log session notices/config (provider, model, verifier, decider,
    STT, overlay, cursor) through the structured logger."""
    if _logging_utils.get_logging_state() is None:
        return
    try:
        notice_list = [str(n) for n in (notices or [])]
    except Exception:
        notice_list = []
    for n in notice_list:
        _cli_log("config", "notice", {"notice": n}, level=logging.INFO)
    try:
        cfg = getattr(session, "config", None)
        provider = getattr(session, "provider", None)
        overlay_obj = getattr(session, "cursor_overlay", None)
        cursor_status = None
        try:
            if overlay_obj is not None and callable(
                    getattr(overlay_obj, "status", None)):
                cursor_status = overlay_obj.status()
        except Exception:
            cursor_status = None
        speech_notes = [n for n in notice_list
                        if "speech" in n.lower() or "stt" in n.lower()]
        overlay_notes = [n for n in notice_list
                         if n.lower().startswith("overlay:")]
        cursor_notes = [n for n in notice_list
                        if n.lower().startswith("cursor overlay:")]
        data = {
            "mode": getattr(cfg, "mode", None),
            "provider": _safe_log_name(provider),
            "provider_model": getattr(provider, "model", None),
            "verifier": _safe_log_name(getattr(cfg, "verifier", None)),
            "decider": _safe_log_name(getattr(cfg, "decider", None)),
            "stt": speech_notes,
            "overlay": overlay_notes,
            "cursor": cursor_notes,
            "cursor_status": cursor_status,
            "notices": notice_list,
        }
        _cli_log("config", "cli_config", data, level=logging.INFO)
    except Exception:
        pass


def _close_cursor_overlay(session, reason: str = "exit") -> None:
    """Stop/close the session cursor overlay exactly once; never raises."""
    if session is None:
        return
    try:
        if getattr(session, "_cursor_overlay_closed", False):
            return
        setattr(session, "_cursor_overlay_closed", True)
    except Exception:
        pass
    overlay = getattr(session, "cursor_overlay", None)
    if overlay is None:
        return
    status = None
    try:
        if callable(getattr(overlay, "status", None)):
            status = overlay.status()
    except Exception:
        status = None
    for name in ("close", "stop"):
        fn = getattr(overlay, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    _cli_log("lifecycle", "cursor_overlay_close", {
        "reason": reason,
        "status": status,
    }, level=logging.INFO)


def _cursor_overlay_request(args, env=None):
    """Resolve --cursor-overlay / --no-cursor-overlay and env precedence.

    Returns (enabled_or_auto, reason, env_override_or_none) where the first
    item is True, False, or None (auto). Explicit CLI flags win over env."""
    env = os.environ if env is None else env
    flag = getattr(args, "cursor_overlay", None)
    if flag is False:
        return False, "disabled by --no-cursor-overlay", None
    raw = str(env.get("OPENSKYDIVE_CURSOR_OVERLAY", "") or "").strip().lower()
    if flag is True:
        override = None
        disabled_by_no = str(
            env.get("OPENSKYDIVE_NO_CURSOR_OVERLAY", "") or "").strip().lower() \
            in ("1", "true", "yes", "on")
        if raw in _CURSOR_DISABLED_ENV or disabled_by_no:
            override = dict(env)
            override.pop("OPENSKYDIVE_NO_CURSOR_OVERLAY", None)
            override["OPENSKYDIVE_CURSOR_OVERLAY"] = "1"
        return True, "enabled by --cursor-overlay", override
    if raw in _CURSOR_DISABLED_ENV:
        return False, "disabled by OPENSKYDIVE_CURSOR_OVERLAY", None
    if raw in _CURSOR_ENABLED_ENV or raw in _CURSOR_RENDERER_ENV:
        return True, f"enabled by OPENSKYDIVE_CURSOR_OVERLAY={raw}", None
    return None, "auto", None


def _cursor_auto_allowed(args, env=None):
    env = os.environ if env is None else env
    if getattr(args, "demo", False):
        return False, "disabled for demo (use --cursor-overlay to enable)"
    backend = str(getattr(args, "display_backend", "auto") or "auto").strip().lower()
    if backend == "synthetic":
        return False, "disabled for synthetic/headless display"
    if backend in ("wayland", "portal"):
        return False, ("disabled on Wayland/portal (global overlay positioning "
                       "unsupported)")
    if ("unittest" in sys.modules
            and create_cursor_overlay is _DEFAULT_CURSOR_FACTORY
            and resolve_cursor_overlay is _DEFAULT_RESOLVE_CURSOR_OVERLAY):
        # Never open a real desktop X window from an unguarded test run.
        return False, "disabled under test runner"
    return True, ""


def _make_cursor_overlay(**kwargs):
    factory = create_cursor_overlay
    if (factory is _DEFAULT_CURSOR_FACTORY
            and resolve_cursor_overlay is not _DEFAULT_RESOLVE_CURSOR_OVERLAY):
        factory = resolve_cursor_overlay
    return factory(**kwargs)


def _resolve_cursor_for_session(args, session, notices) -> None:
    request, reason, env_override = _cursor_overlay_request(args)
    if request is None:
        allowed, auto_reason = _cursor_auto_allowed(args)
        if allowed:
            enabled, renderer = True, "auto"
        else:
            enabled, renderer = False, "headless"
            reason = auto_reason
    else:
        enabled = bool(request)
        renderer = "auto" if enabled else "headless"
    kwargs = {"enabled": enabled, "renderer": renderer}
    if env_override is not None:
        kwargs["env"] = env_override
    overlay = None
    try:
        overlay = _make_cursor_overlay(**kwargs)
    except Exception as exc:
        try:
            overlay = _make_cursor_overlay(enabled=False, renderer="headless")
        except Exception:
            overlay = None
        reason = (f"cursor overlay unavailable "
                  f"({type(exc).__name__}: {exc})")
    if overlay is None:
        notices.append(f"cursor overlay: unavailable ({reason})")
        return
    try:
        if not getattr(overlay, "started", False):
            starter = getattr(overlay, "start", None)
            if callable(starter):
                starter()
    except Exception:
        pass
    try:
        session.cursor_overlay = overlay
        session._cursor_overlay_closed = False
    except Exception:
        pass
    note = ""
    try:
        note = str(getattr(overlay, "note", "") or "")
    except Exception:
        note = ""
    if not note:
        try:
            status = overlay.status()
            if isinstance(status, dict):
                note = str(status.get("reason") or status.get("renderer") or "")
        except Exception:
            pass
    if not note:
        note = type(overlay).__name__
    if not enabled and reason:
        note = reason
    notices.append(f"cursor overlay: {note}")


def _close_guidance_overlay(session, reason: str = "exit") -> None:
    """Close the separate desktop guidance surface once; never raises."""
    if session is None:
        return
    try:
        if getattr(session, "_guidance_overlay_closed", False):
            return
        setattr(session, "_guidance_overlay_closed", True)
    except Exception:
        pass
    overlay = getattr(session, "guidance_overlay", None)
    if overlay is None:
        return
    status = None
    try:
        status = overlay.status()
    except Exception:
        pass
    for name in ("close", "stop"):
        fn = getattr(overlay, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    _cli_log("lifecycle", "guidance_overlay_close", {
        "reason": reason, "status": status,
    }, level=logging.INFO)


def _resolve_recipe_store(args, session, notices) -> None:
    """Attach the verified-success recipe store and wrap the provider."""
    explicit = getattr(args, "recipes", None)
    env_flag = str(os.environ.get("OPENSKYDIVE_RECIPES", "")).strip().lower()
    if explicit is False or env_flag in ("0", "false", "off", "no", "disable", "disabled"):
        return
    if getattr(args, "demo", False):
        return
    if (explicit is None and not env_flag and "unittest" in sys.modules
            and not os.environ.get("OPENSKYDIVE_RECIPE_FILE")):
        return
    try:
        from .recipes import RecipeProvider, resolve_recipe_store
        store = resolve_recipe_store()
        if not store.enabled:
            return
        session.recipe_store = store
        session.provider = RecipeProvider(session.provider, store)
        notices.append(
            f"learned recipes: enabled ({store.stats()['path']})")
    except Exception as exc:
        notices.append(f"learned recipes: unavailable ({type(exc).__name__}: {exc})")


def _resolve_guidance_for_session(args, session, notices) -> None:
    """Create the separate floating guidance-card overlay when available."""
    explicit = getattr(args, "guidance_overlay", None)
    env_flag = str(os.environ.get("OPENSKYDIVE_GUIDANCE_OVERLAY", "")).strip().lower()
    disabled_env = env_flag in ("0", "false", "off", "no", "disable", "disabled")
    enabled_env = env_flag in ("1", "true", "on", "yes", "enable", "enabled")
    if explicit is False or (explicit is None and disabled_env):
        return
    if explicit is None and not enabled_env:
        if getattr(args, "demo", False):
            return
        backend = str(getattr(args, "display_backend", "auto") or "auto").lower()
        if backend in ("synthetic", "wayland", "portal"):
            return
        if not os.environ.get("DISPLAY"):
            return
        if "unittest" in sys.modules:
            # Do not pop real X windows from unguarded unit tests.
            return
    if getattr(args, "demo", False) or not os.environ.get("DISPLAY"):
        return
    try:
        from .guidance_overlay import GuidanceOverlay
        overlay = GuidanceOverlay()
        overlay.start()
        session.guidance_overlay = overlay
        session._guidance_overlay_closed = False
        render_mode = overlay.status().get("render_mode") or "x11"
        notices.append(
            f"guidance overlay: floating step cards ({render_mode}, click-through)")
    except Exception as exc:
        notices.append(
            f"guidance overlay: unavailable ({type(exc).__name__}: {exc})")


def _x11_private_candidates():
    """Visible X11 windows as privacy.TargetCandidate entries."""
    import re
    import subprocess
    from .privacy import ProcessProbe, TargetCandidate

    try:
        r = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "."],
            capture_output=True, text=True, timeout=3,
            stdin=subprocess.DEVNULL)
        ids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]             if r.returncode == 0 else []
    except Exception:
        ids = []
    probe = ProcessProbe()
    out = []
    aliases = {
        "gnome-calculator": ("Calculator", "gnome calculator"),
        "google-chrome": ("Google Chrome", "Chrome"),
        "chromium": ("Chromium",),
        "nemo": ("Files", "Nemo", "File Manager"),
        "xed": ("Text Editor", "xed"),
        "code": ("Visual Studio Code", "code"),
    }
    for wid in ids:
        try:
            pr = subprocess.run(
                ["xprop", "-id", str(wid), "_NET_WM_PID", "WM_CLASS"],
                capture_output=True, text=True, timeout=2,
                stdin=subprocess.DEVNULL)
            text = pr.stdout or ""
        except Exception:
            continue
        m = re.search(r"_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)", text)
        if not m:
            continue
        pid = int(m.group(1))
        start = probe.start_time(pid)
        if start is None:
            continue
        classes = re.findall(r'"([^"]+)"', text.split("WM_CLASS", 1)[-1]) \
            if "WM_CLASS" in text else []
        names = list(probe.names(pid))
        for cls in classes:
            if cls and cls not in names:
                names.append(cls)
        low = {n.lower() for n in names}
        for key, extra in aliases.items():
            if key in low:
                names.extend(extra)
        name = probe.comm(pid) or (classes[0] if classes else "")
        out.append(TargetCandidate(
            pid=pid, name=name, exe=probe.exe_path(pid) or "",
            start_time=start, window_id=int(wid),
            names=names, display=os.environ.get("DISPLAY")))
    return out


def _resolve_private_binding(query: str):
    from .privacy import PrivacyError, resolve_target
    if not os.environ.get("DISPLAY"):
        raise PrivacyError("--private requires an X11 DISPLAY for target binding")
    return resolve_target(query, _x11_private_candidates())


def _resolve_routines(args, session, notices) -> None:
    """Attach routine replay/save support (--routine-run/--routine-save)."""
    run_name = getattr(args, "routine_run", None)
    save_name = getattr(args, "routine_save", None)
    if not run_name and not save_name:
        return
    if ("unittest" in sys.modules
            and not os.environ.get("OPENSKYDIVE_ROUTINES_FILE")):
        return
    from .routines import (
        RoutineError, RoutineReplayProvider, Routines, default_routines_path,
    )
    store = Routines(default_routines_path())
    if run_name:
        entry = store.get(run_name)
        if entry is None:
            raise ValueError(f"--routine-run {run_name!r}: routine not found")
        try:
            actions = store.replay_actions(run_name)
        except RoutineError as exc:
            raise ValueError(str(exc)) from None
        session.provider = RoutineReplayProvider(
            session.provider, entry["name"], actions)
        session.routine_store = store
        store.record_use(run_name)
        request = entry.get("request") or f"run routine {entry['name']}"
        args.instruction = request
        notices.append(
            f"routine replay: {entry['name']} ({len(actions)} steps)")
    if save_name:
        session.routine_store = store
        session.routine_save_name = save_name
        notices.append(f"routine save: verified result will be saved as {save_name}")
    if not run_name:
        # Store still needed for --routine-save.
        session.routine_store = store


def _resolve_app_notes(args, session, notices) -> None:
    """Attach per-app notes store; apply --app-note/--forget-app-notes flags."""
    from .app_notes import AppNotes, AppNotesError, default_notes_path
    explicit_args = bool(getattr(args, "app_note", None)
                         or getattr(args, "forget_app_notes", None))
    if ("unittest" in sys.modules
            and not os.environ.get("OPENSKYDIVE_APP_NOTES_FILE")
            and not explicit_args):
        return
    try:
        notes = AppNotes(default_notes_path())
        for raw in getattr(args, "app_note", None) or []:
            if "=" not in raw:
                notices.append("app note ignored (expected APP=TEXT)")
                continue
            app, line = raw.split("=", 1)
            stored, lines = notes.add(app, line)
            notices.append(f"app note added for {stored} ({len(lines)} notes)")
        for app in getattr(args, "forget_app_notes", None) or []:
            removed = notes.remove(app)
            if removed:
                notices.append(f"app notes removed for {removed}")
        session.app_notes = notes
    except AppNotesError as exc:
        notices.append(f"app notes: unavailable ({exc})")
    except Exception as exc:
        notices.append(f"app notes: unavailable ({type(exc).__name__}: {exc})")


def build_session(args):
    notices: list[str] = []
    idle_s = getattr(args, "idle_unload_s", None)
    if idle_s is not None:
        from .server_lifecycle import configure
        configure(idle_s)
    # Capture gates: fail closed before opening any capture backend.
    from .capture_gates import (
        validate_display_selection, validate_exclusions,
    )
    display_index = validate_display_selection(
        getattr(args, "display", 0), args.display_backend)
    excluded_apps = validate_exclusions(
        args.display_backend, getattr(args, "exclude_app", None))
    private_binding = None
    private_scope = None
    private_query = getattr(args, "private", None)
    if private_query:
        private_binding = _resolve_private_binding(private_query)
        private_scope = private_binding
    frame_source, note = resolve_frame_source(
        args.display_backend, private_scope=private_scope)
    notices.append(f"frames: {note}")
    if getattr(args, "display", 0):
        notices.append(f"display: {display_index} (primary)")
    if excluded_apps:
        notices.append(f"excluded apps: {', '.join(excluded_apps)}")
    if private_binding is not None:
        notices.append(
            f"private mode: target pid={private_binding.pid} "
            f"name={private_binding.name or '?'} "
            f"window_id={private_binding.window_id} (capture-only)")
    input_kind = ("wayland" if args.display_backend == "portal"
                  else args.display_backend)
    input_backend, note = resolve_input_backend(input_kind)
    notices.append(f"input: {note}")

    from . import settings as settings_store
    saved_settings = settings_store.load_settings()
    cli_settings = {}
    if getattr(args, "backend", None) is not None:
        cli_settings["backend"] = args.backend
    if getattr(args, "model", None) is not None:
        cli_settings["model"] = args.model
    if getattr(args, "base_url", None) is not None:
        cli_settings["base_url"] = args.base_url
    effective = settings_store.effective_settings(
        cli_settings, saved=saved_settings)

    provider, note = settings_store.build_provider(effective)
    notices.append(f"provider: {note}")

    if getattr(args, "decider", None) is not None:
        decider_raw = args.decider
        decider_model = ""
    elif "OPENSKYDIVE_DECIDER" in os.environ:
        decider_raw = os.environ.get("OPENSKYDIVE_DECIDER", "")
        decider_model = ""
    else:
        decider_raw = saved_settings.get("decider", "off")
        decider_model = str(saved_settings.get("decider_model") or "").strip()
    decider_spec = str(decider_raw).strip()
    if decider_spec == "":
        raise ValueError("decider spec must not be empty (use 'off' to disable)")
    decider = None
    if decider_spec.lower() != "off":
        resolve_spec = decider_spec
        if (decider_model and ":" not in decider_spec
                and decider_spec.lower() in ("openai-compatible", "ollaya")):
            resolve_spec = f"{decider_spec}:{decider_model}"
        decider_settings = dict(effective)
        decider_settings["decider"] = resolve_spec
        decider_settings["decider_model"] = decider_model
        decider = settings_store.build_decider(decider_settings)
        notices.append(
            f"decider: {getattr(decider, 'backend', None) or getattr(decider, 'name', decider_spec)}")

    if getattr(args, "verify", None) is not None:
        verify_raw = args.verify
        verify_model = ""
    elif "OPENSKYDIVE_VERIFIER" in os.environ:
        verify_raw = os.environ.get("OPENSKYDIVE_VERIFIER", "")
        verify_model = ""
    else:
        verify_raw = saved_settings.get("verifier", "off")
        verify_model = str(saved_settings.get("verifier_model") or "").strip()
    verify_spec = str(verify_raw).strip()
    if verify_spec == "":
        raise ValueError("verifier spec must not be empty (use 'off' to disable)")
    verifier = None
    if verify_spec.lower() != "off":
        resolve_spec = verify_spec
        if (verify_model and ":" not in verify_spec
                and verify_spec.lower() in ("openai-compatible", "ollaya")):
            resolve_spec = f"{verify_spec}:{verify_model}"
        verify_settings = dict(effective)
        verify_settings["verifier"] = resolve_spec
        verify_settings["verifier_model"] = verify_model
        verifier = settings_store.build_verifier(verify_settings)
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
    stt_choice = str(effective.get("stt") or "auto").strip().lower()
    if (stt_choice in ("hex", "whisper")
            and "OPENSKYDIVE_GUI_STT" not in os.environ):
        os.environ["OPENSKYDIVE_GUI_STT"] = stt_choice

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
        stream_frames=max(1, int(getattr(args, "stream_frames", 3))),
        retain_frames=args.retain_frames,
        output_dir=Path(args.output_dir),
        takeover_pause_timeout=args.takeover_timeout,
        takeover_auto_resume_s=getattr(args, "takeover_auto_resume", 10.0),
        max_steps=(int(args.max_steps) if getattr(args, "max_steps", None)
                   is not None else 25),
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
        private=(private_binding.to_dict() if private_binding is not None else None),
        privacy=({"mode": "private", "pid": private_binding.pid}
                 if private_binding is not None else None),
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
    from .gui import provider_is_mock
    env = os.environ
    explicit_mock = (
        getattr(args, "backend", None) == "mock"
        or (env.get("OPENSKYDIVE_BACKEND", "").strip().lower() == "mock")
        or str(saved_settings.get("backend") or "").strip().lower() == "mock"
        or bool(effective.get("allow_mock"))
        or env.get("OPENSKYDIVE_ALLOW_MOCK", "").strip().lower()
        in ("1", "true", "on", "yes")
    )
    allow_mock = bool(provider_is_mock(provider) and explicit_mock)
    try:
        session.allow_mock = allow_mock
    except Exception:
        pass
    try:
        config.allow_mock = allow_mock
    except Exception:
        pass
    holder["session"] = session
    _resolve_cursor_for_session(args, session, notices)
    _resolve_guidance_for_session(args, session, notices)
    _resolve_recipe_store(args, session, notices)
    _resolve_app_notes(args, session, notices)
    _resolve_routines(args, session, notices)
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


def _handle_voice_stop_utterance(session, transcript: str) -> bool:
    """Handle a voice transcript that consists only of stop phrases.

    Returns True when handled (so callers skip decider/planner). If a task
    is running, ask the session to stop; otherwise ignore it.
    """
    if not is_stop_utterance(transcript):
        return False
    running = getattr(session, "state", None) == "running"
    stopped = False
    if running:
        stop_fn = getattr(session, "stop", None)
        if callable(stop_fn):
            try:
                stop_fn()
                stopped = True
            except Exception as exc:
                _cli_log("error", "voice_stop_failed",
                         {"error_type": type(exc).__name__},
                         level=logging.WARNING)
    if stopped:
        print("voice: stop utterance — stopped the running task")
    else:
        print("voice: stop utterance — nothing running; ignored")
    _cli_log("voice", "stop_utterance", {
        "running": running,
        "stopped": stopped,
        "transcript_chars": len(transcript or ""),
    }, level=logging.INFO)
    return True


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
    if mode.startswith("voice") and _handle_voice_stop_utterance(
            session, instruction):
        return SessionResult(instruction=instruction, input_mode=mode)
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

    Delegates to the shared :func:`decide.voice_gate_sync` helper: asks the
    configured decider for both ``addressed_to_agent`` and
    ``intent_complete`` in one text-only call (no state payload, so Ollaya
    receives ``"User says: ..."``), applies the decider's calibrated
    threshold (0.5 generic, 0.60 laya, 0.30 decima fallback), rejects
    trailing partials / fewer than two words regardless of model score,
    and fails open with a redacted warning on missing/malformed answers or
    exceptions (failures are never cached). Valid verdicts are memoized
    under the exact ``text`` key when ``cache`` is provided.
    """
    if cache is not None and text in cache:
        return bool(cache[text])
    decider = getattr(getattr(session, "config", None), "decider", None)
    if decider is None or not text:
        return True
    from .decide import voice_gate_sync
    result = voice_gate_sync(decider, text, cache=cache)
    if result.error:
        print(f"openskydive: decider check failed ({result.error}); "
              "allowing voice request", file=sys.stderr)
    return bool(result.verdict)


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
    last_stop = None
    decision_cache: dict[str, bool] = {}
    stream.start()
    try:
        while True:
            partial = stream.next_partial(timeout=30)
            if partial is None:
                break
            _set_listening(session, 0.6)
            if is_stop_utterance(partial):
                if partial != last_stop:
                    _handle_voice_stop_utterance(session, partial)
                    last_stop = partial
                continue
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
    if final and is_stop_utterance(final):
        if final != last_stop:
            _handle_voice_stop_utterance(session, final)
        return partial_results, final_result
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
                              listen_ptt: bool = False, use_vad: bool = False):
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
        if use_vad:
            from .voice import audio_utterances
            segment_iter = audio_utterances(
                tapped_chunks(source.chunks(), _tap), rate=16000)
        else:
            segment_iter = audio_segments(
                tapped_chunks(source.chunks(), _tap), seg_bytes)
        try:
            for seg in segment_iter:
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


def run_demo(args, log_state=None) -> int:
    print("OpenSkydive demo — headless synthetic desktop, mock provider, no API key.")
    demo_args = argparse.Namespace(**{**vars(args),
                                      "display_backend": "synthetic",
                                      "backend": "mock", "overlay": "headless",
                                      "takeover_timeout": (0.15 if args.takeover_timeout is None
                                                           else args.takeover_timeout)})
    session, _, notices = build_session(demo_args)
    try:
        _log_notices(session, notices)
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
    finally:
        _close_cursor_overlay(session, reason="demo")
        _close_guidance_overlay(session, reason="demo")


def run_repl(args, session, speech_input) -> int:
    try:
        return _run_repl_loop(args, session, speech_input)
    finally:
        _close_cursor_overlay(session, reason="repl")
        _close_guidance_overlay(session, reason="repl")


def _run_repl_loop(args, session, speech_input) -> int:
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
            if _handle_voice_stop_utterance(session, transcript):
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


def _dispatch_cli(p, args, session, speech_input) -> int:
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
            _cli_log("error", "gui_error", {"error": str(exc)},
                     level=logging.ERROR)
            print(f"openskydive: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.voice_audio_stream:
        source, note = resolve_audio_chunk_source()
        print(f"(audio stream: {note})")
        if source is None:
            _cli_log("error", "audio_source_unavailable", {"note": note},
                     level=logging.ERROR)
            return 2
        if not source.start():
            _cli_log("error", "audio_source_start_failed",
                     {"error": str(getattr(source, "error", ""))},
                     level=logging.ERROR)
            print(f"openskydive: audio chunk source failed to start: "
                  f"{source.error}", file=sys.stderr)
            return 2
        # Realtime loop: one guarded audio step per segment against a
        # fresh frame (speak -> act -> re-perceive), until the recorder
        # ends, goes idle 30 s, or --max-seconds elapses. A finite
        # recorder clip yields its segments back-to-back (single-use).
        # With --listen-shortcut/--listen-ptt the Ctrl+Space watcher
        # gates sending (see _run_voice_audio_stream).
        seg_s = (args.voice_audio_segment_s
                 if getattr(args, "voice_audio_segment_s", None) is not None
                 else 3.0)
        seg_bytes = max(1, int(16000 * 2 * seg_s))
        vad_flag = getattr(args, "voice_audio_vad", None)
        if vad_flag is None:
            use_vad = getattr(args, "voice_audio_segment_s", None) is None
        else:
            use_vad = bool(vad_flag)
        try:
            results = _run_voice_audio_stream(
                session, source, seg_bytes,
                max_seconds=args.max_seconds,
                listen_shortcut=getattr(args, "listen_shortcut", False),
                listen_ptt=getattr(args, "listen_ptt", False),
                use_vad=use_vad)
        finally:
            source.close()
        if args.events_json:
            _write_events_json(args.events_json, results)
        return 0 if any(r.executed for r in results) else 1
    if args.voice_stream:
        stream, note = resolve_speech_stream()
        print(f"(voice stream: {note})")
        if stream is None:
            _cli_log("error", "voice_stream_unavailable", {"note": note},
                     level=logging.ERROR)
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
                if _handle_voice_stop_utterance(session, transcript):
                    if args.events_json:
                        _write_events_json(args.events_json, [])
                    return 0
                instruction, mode = transcript, "voice"
            else:
                print("(voice: no transcript; falling back to --instruction text)")
        if not instruction:
            _cli_log("error", "missing_instruction",
                     {"voice": bool(args.voice)}, level=logging.ERROR)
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


def _log_cli_exit(exit_code: int, args=None) -> None:
    if _logging_utils.get_logging_state() is None:
        return
    data = {"exit_code": int(exit_code)}
    if args is not None:
        data.update({
            "demo": bool(getattr(args, "demo", False)),
            "gui": bool(getattr(args, "gui", False)),
            "mode": getattr(args, "mode", None),
            "voice_stream": bool(getattr(args, "voice_stream", False)),
            "voice_audio_stream": bool(
                getattr(args, "voice_audio_stream", False)),
            "instruction": bool(getattr(args, "instruction", None)),
        })
    _cli_log("lifecycle", "exit", data, level=logging.INFO)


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
    p.add_argument("--backend", default=None,
                   choices=["auto", "mock", "dexter", "d1-omni", "hybrid", "planned", "openai-compatible", "fallback", "realtime-audio"],
                   help="provider/backend strategy (default: saved settings, env OPENSKYDIVE_BACKEND, or auto)")
    p.add_argument("--display-backend", default="auto",
                   choices=["auto", "synthetic", "x11", "wayland", "portal"])
    p.add_argument("--display", type=int, default=0, metavar="N",
                   help="monitor/display index to capture (default 0); an "
                        "invalid or unsupported index is refused fail-closed")
    p.add_argument("--exclude-app", action="append", default=None,
                   metavar="APP",
                   help="hide an app from capture; refused fail-closed on "
                        "backends that cannot honor exclusions")
    p.add_argument("--private", metavar="APP|pid:N", default=None,
                   help="private capture: bind one app instance (exact app "
                        "name or pid:N) and capture only its windows onto a "
                        "black canvas (fail-closed; no fullscreen fallback)")
    p.add_argument("--overlay", default="auto", choices=["auto", "headless", "tk"])
    p.add_argument("--cursor-overlay", action=argparse.BooleanOptionalAction,
                   default=None,
                   help="system-wide stateful cursor on X11 (Freefall-style); "
                        "auto when X11 DISPLAY is available in interactive CLI/GUI, "
                        "disabled headless/demo unless explicit (--cursor-overlay / "
                        "--no-cursor-overlay; env OPENSKYDIVE_CURSOR_OVERLAY=auto|1|0; "
                        "Wayland/headless degrades with a notice)")
    p.add_argument("--guidance-overlay", action=argparse.BooleanOptionalAction,
                   default=None,
                   help="separate transparent click-through X11 plane that writes "
                        "floating guidance step cards over any app (Freefall-style); "
                        "auto on X11 DISPLAY, off for headless/demo; env "
                        "OPENSKYDIVE_GUIDANCE_OVERLAY=auto|1|0")
    p.add_argument("--app-note", action="append", default=None,
                   metavar="APP=TEXT",
                   help="add one per-app note (repeatable; active app only, "
                        "capped; stored 0600 in app-notes.json)")
    p.add_argument("--forget-app-notes", action="append", default=None,
                   metavar="APP",
                   help="remove all per-app notes for APP")
    p.add_argument("--routine-save", metavar="NAME", default=None,
                   help="after this instruction is independently verified, "
                        "save its coordinate-free actions as routine NAME")
    p.add_argument("--routine-run", metavar="NAME", default=None,
                   help="replay saved routine NAME through the normal safety "
                        "guard/executor/verifier using its saved request")
    p.add_argument("--recipes", action=argparse.BooleanOptionalAction,
                   default=None,
                   help="learn and reuse verified-success task recipes "
                        "(exact + parameterized workflows; coordinate-free only); "
                        "in-memory lookup replaces planner calls on repeat tasks; "
                        "env OPENSKYDIVE_RECIPES=1|0, file "
                        "OPENSKYDIVE_RECIPE_FILE or ~/.local/state/openskydive/recipes.json")
    p.add_argument("--log-dir", default=None,
                   help="directory for structured debug logs and events.jsonl "
                        "(default: OPENSKYDIVE_LOG_DIR or "
                        "~/.local/state/openskydive/logs)")
    p.add_argument("--log-level", default="DEBUG",
                   help="file log level: DEBUG|INFO|WARNING|ERROR|CRITICAL "
                        "(default: DEBUG)")
    p.add_argument("--log-bodies", action=argparse.BooleanOptionalAction,
                   default=None,
                   help="include full prompt/response/action bodies in logs "
                        "(default on unless --no-log-bodies or "
                        "OPENSKYDIVE_LOG_BODIES=0)")
    p.add_argument("--fps", type=float, default=None,
                   help="frame-stream fps (default: tier preset — 5 default tier, 15 fastest)")
    p.add_argument("--tier", default="default", choices=list(TIERS),
                   help="speed tier preset for fps/provider timeout (local analogue of Skydive Default/Fastest)")
    p.add_argument("--usage-limit-s", type=float, default=None,
                   help="cumulative session seconds budget across instructions; stops with reason 'usage-limit' when exhausted")
    p.add_argument("--stream-frames", type=int, default=3,
                   help="recent frames sent per plan_stream call (1=latest only, default 3; more frames = much larger/slower live-model calls)")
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
    p.add_argument("--voice-audio-vad", action=argparse.BooleanOptionalAction,
                   default=None,
                   help="endpoint --voice-audio-stream with energy VAD "
                        "(Freefall-style 500 ms hangover) instead of fixed "
                        "timer segments; auto-on unless --voice-audio-segment-s "
                        "is explicitly given")
    p.add_argument("--voice-audio-segment-s", type=float, default=None,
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
    p.add_argument("--takeover-auto-resume", type=float, default=10.0,
                   metavar="SECONDS",
                   help="after user takeover, auto-resume once the pointer is "
                        "idle for SECONDS (default 10; 0 disables)")
    p.add_argument("--max-seconds", type=float, default=None,
                   help="per-instruction wall-clock budget; stops with reason 'deadline'")
    p.add_argument("--max-steps", type=int, default=None, metavar="N",
                   help="maximum planner actions per instruction (default 25); "
                        "useful for complex multi-shape drawing tasks")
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

    # Structured logging comes up before any session/demo/GUI work.
    log_state = _init_cli_logging(args, argv)

    if getattr(args, "gui", False) and args.overlay == "auto":
        # The control window is its own Tk root; avoid a second Tk
        # interpreter from the overlay by defaulting it to headless.
        args.overlay = "headless"

    exit_code = 0
    session = None
    try:
        if args.demo:
            exit_code = run_demo(args, log_state=log_state)
            return exit_code

        try:
            session, speech_input, notices = build_session(args)
        except (BackendUnavailable, ProviderError, ValueError) as exc:
            _cli_log("error", "startup_error",
                     {"error": str(exc)}, level=logging.ERROR)
            print(f"openskydive: {exc}", file=sys.stderr)
            exit_code = 2
            return exit_code
        if log_state is not None:
            _log_notices(session, notices)
        for n in notices:
            print(f"({n})")

        exit_code = _dispatch_cli(p, args, session, speech_input)
        return exit_code
    except KeyboardInterrupt:
        _cli_log("lifecycle", "interrupt",
                 {"reason": "KeyboardInterrupt"}, level=logging.WARNING)
        try:
            print("", file=sys.stderr)
        except Exception:
            pass
        exit_code = 130
        return exit_code
    except Exception as exc:
        try:
            if _logging_utils.get_logging_state() is not None:
                _logging_utils.log_exception(
                    "cli", exc, event="unhandled_error")
            else:
                _cli_log("error", "unhandled_error",
                         {"error": f"{type(exc).__name__}: {exc}"},
                         level=logging.ERROR)
        except Exception:
            pass
        exit_code = 1
        raise
    finally:
        if session is not None:
            _close_cursor_overlay(session, reason="exit")
            _close_guidance_overlay(session, reason="exit")
        _log_cli_exit(exit_code, args)


if __name__ == "__main__":
    raise SystemExit(main())
