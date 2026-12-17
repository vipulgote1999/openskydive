"""Linux input injection (Skydive parity F4/F8).

Backends: synthetic (headless), X11 (``xdotool``), Wayland (``ydotool`` /
``wtype`` where the compositor permits). Patterns adopted from the
evaluated `saadkamal/opensky` prior art (see docs/UPSTREAM.md), written
independently here:

- argv-only subprocess execution — prompt text is never interpolated
  into a shell;
- typed text goes via stdin where the tool supports it;
- coordinates are validated ints (see actions.Action);
- Wayland never silently falls through to X11 input.
"""
from __future__ import annotations

import json
import logging

import os
import shutil
import re
import subprocess
import threading
import time
import webbrowser

from . import logging_utils as _logging_utils
from .actions import Action, validate_url
from .frames import BackendUnavailable


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _error_text(exc) -> str:
    try:
        text = _logging_utils.redact(
            f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException)
            else str(exc))
    except Exception:
        text = type(exc).__name__ if isinstance(exc, BaseException) else str(exc)
    return " ".join(str(text).split())[:300]


def _safe_url_for_log(url, limit: int = 500) -> str:
    try:
        text = _logging_utils.redact(str(url))
    except Exception:
        text = str(url)
    if "?" in text:
        text = text.split("?", 1)[0] + "?[redacted]"
    if "#" in text:
        text = text.split("#", 1)[0] + "#[redacted]"
    return text[:limit]


def _log_action_event(event: str, data=None, *,
                      level: int = logging.DEBUG,
                      component: str = "action") -> None:
    if not _logging_active():
        return
    try:
        _logging_utils.log_event(
            "action", event, data or {}, level=level, component=component)
    except Exception:
        pass


def _backend_label(backend) -> str:
    return str(getattr(backend, "name", "") or type(backend).__name__)


def _run(argv: list[str], stdin_text: str | None = None,
         timeout: float = 10) -> None:
    try:
        if stdin_text is None:
            subprocess.run(argv, text=True, check=True, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        else:
            subprocess.run(argv, input=stdin_text, text=True, check=True,
                           capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise BackendUnavailable(f"required tool not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackendUnavailable(
            f"{argv[0]} timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        raise BackendUnavailable(
            f"{argv[0]} failed ({exc.returncode}): {(exc.stderr or '').strip()[:200]}"
        ) from exc


_APP_ID_MAP = {
    "google chrome": "google-chrome", "chrome": "google-chrome",
    "chromium": "chromium", "chromium browser": "chromium",
    "brave": "brave-browser", "brave browser": "brave-browser",
    "microsoft edge": "microsoft-edge", "ms edge": "microsoft-edge",
    "edge": "microsoft-edge",
    "libreoffice calc": "libreoffice-calc",
    "libreoffice writer": "libreoffice-writer",
    "libreoffice impress": "libreoffice-impress",
    "visual studio code": "code", "vscode": "code",
    # Live models ask for the app by binary/display name; gtk-launch
    # needs the reverse-DNS desktop id (observed on Ubuntu 24.04:
    # "open_app xed" failed while org.x.editor launches).
    "xed": "org.x.editor", "text editor": "org.x.editor",
    "calculator": "org.gnome.Calculator",
    "gnome calculator": "org.gnome.Calculator",
    "files": "nemo", "file manager": "nemo", "nemo": "nemo",
    "nemo files": "nemo", "files app": "nemo", "files app (nemo)": "nemo",
    "files (nemo)": "nemo", "nautilus": "nemo", "thunar": "nemo",
}

# Preferred browser binaries for URL opening / browser app fallback.
_BROWSER_CANDIDATES = (
    "google-chrome", "chromium", "chromium-browser",
    "brave-browser", "microsoft-edge",
)
_BROWSER_APP_ALIASES = frozenset({
    "chrome", "google chrome", "chromium", "chromium browser",
    "brave", "brave browser", "microsoft edge", "ms edge", "edge",
})
# Extra desktop ids to try when gtk-launch does not know a browser's
# primary id (e.g. google-chrome vs chromium naming).
_BROWSER_EXTRA_CANDIDATES = {
    "google-chrome": ("google-chrome-stable", "chromium",
                      "chromium-browser", "brave-browser", "microsoft-edge"),
    "chromium": ("chromium-browser", "google-chrome", "brave-browser"),
    "brave-browser": ("brave", "chromium", "google-chrome"),
    "microsoft-edge": ("microsoft-edge-stable", "google-chrome"),
}
_WEB_SERVICE_URLS = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "github": "https://github.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com",
}
_DOMAIN_RE = re.compile(
    r"^(?!.*\.desktop$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?P<tld>[a-z]{2,24})(?::\d{1,5})?(?:[/?#][^\s]*)?$",
    re.I,
)
_APP_TASK_WORDS = frozenset({
    "navigate", "click", "type", "search", "watch", "then", "play",
})


_APP_CLASS_ALIASES = {
    "files": ("nemo",), "file manager": ("nemo",), "nemo": ("nemo",),
    "text editor": ("xed",), "xed": ("xed",),
    "calculator": ("calculator", "gnome-calculator"),
    "gnome calculator": ("calculator", "gnome-calculator"),
    "google chrome": ("google-chrome", "chrome"),
    "chrome": ("google-chrome", "chrome"),
    "chromium": ("chromium", "chromium-browser"),
    "brave": ("brave-browser", "brave"),
    "firefox": ("firefox",),
    "visual studio code": ("code",), "vscode": ("code",),
    "terminal": ("terminal", "gnome-terminal"),
    "settings": ("gnome-control-center", "settings"),
}


def _class_matches_token(wm_class: str, token: str) -> bool:
    """True when a WM_CLASS property contains *token* as a whole class
    component (case-insensitive). Prevents substring collisions such as
    token ``calc`` matching GNOME Calculator (``gnome-calculator``) when
    opening LibreOffice Calc."""
    tok = str(token or "").strip().lower()
    if not tok:
        return False
    for m in re.finditer(r'"([^"]+)"', str(wm_class or "")):
        comp = m.group(1).strip().lower()
        if comp == tok or comp.rsplit(".", 1)[-1] == tok:
            return True
    return False


def _app_match_tokens(app) -> list[str]:
    """WM_CLASS / title match tokens for re-activating a running app."""
    raw = str(app or "").strip().lower()
    if not raw:
        return []
    tokens: list[str] = []
    for tok in _APP_CLASS_ALIASES.get(raw, ()):
        tokens.append(tok)
    norm = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if norm:
        tokens.append(norm)
    try:
        for cand in _app_candidates(str(app)):
            c = cand.lower()
            if c.endswith(".desktop"):
                c = c[:-len(".desktop")]
            tokens.append(c)
            last = re.split(r"[.\-_]", c)[-1]
            if last:
                tokens.append(last)
    except Exception:
        pass
    out: list[str] = []
    for tok in tokens:
        if len(tok) < 2 or tok in out:
            continue
        if not re.match(r"^[a-z0-9._-]+$", tok):
            continue
        out.append(tok)
    return out


def _app_variants(app) -> list[str]:
    """Plausible normalized app names for alias/class lookup."""
    raw = str(app).strip()
    if raw.lower().endswith(".desktop"):
        raw = raw[:-8].strip()
    variants: list[str] = []
    def add(value):
        v = re.sub(r"\s+", " ", str(value or "").strip()).strip(" ,;:-")
        if v and v.lower() not in [x.lower() for x in variants]:
            variants.append(v)
    add(raw)
    # "Files (Nemo)" / "Text Editor (xed)" / "Files app (Nemo)"
    for inner in re.findall(r"\(([^()]*)\)", raw):
        add(inner)
    stripped = re.sub(r"\([^()]*\)", " ", raw)
    stripped = re.sub(r"\s+\bapp\b\s*$", "", stripped.strip(), flags=re.I)
    add(stripped)
    for part in re.split(r"[/|,]", stripped):
        add(part)
    return variants


def _app_candidates(app) -> list[str]:
    """gtk-launch desktop-id candidates for a model-supplied app name:
    known display-name mapping first, then the raw name, then a
    lower-hyphenated normalization (live models say e.g.
    "Google Chrome"/"LibreOffice Calc", gtk-launch wants ids)."""
    raw = str(app).strip()
    base = raw[:-8] if raw.lower().endswith(".desktop") else raw
    variants = _app_variants(raw)
    mapped = None
    for v in variants:
        mapped = _APP_ID_MAP.get(v.lower())
        if mapped:
            break
    out = []
    def push(cand):
        if cand and cand not in out:
            out.append(cand)
    push(mapped)
    for v in variants:
        push(v)
        push(re.sub(r"[^a-z0-9]+", "-", v.lower()).strip("-"))
    # Preserve raw as a last-resort candidate (existing behavior).
    push(base)
    norm = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    extras = _BROWSER_EXTRA_CANDIDATES.get((mapped or norm).lower(), ())
    for cand in extras:
        push(cand)
    return out or [raw]


def _app_url_target(app, *, allow_known: bool = False) -> str | None:
    """Return a safe http(s) URL when *app* is a URL, domain, or (with
    allow_known) a known web-service name; otherwise None."""
    raw = str(app).strip().strip('"\'')
    if not raw:
        return None
    # Any explicit scheme: only http(s) is allowed; reject javascript:,
    # file:, data:, etc. instead of feeding them to the browser.
    if re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.I):
        if not re.match(r"^https?://", raw, re.I):
            return None
        try:
            return validate_url(raw)
        except (TypeError, ValueError):
            return None
    low = re.sub(r"\s+", " ", raw.lower()).strip()
    if allow_known:
        mapped = _WEB_SERVICE_URLS.get(low)
        if mapped:
            return mapped
    if _DOMAIN_RE.match(low):
        url = "https://" + low
        try:
            return validate_url(url)
        except (TypeError, ValueError):
            return None
    return None


def _validate_app_launch_name(app: str) -> str:
    raw = str(app).strip()
    if not raw:
        raise BackendUnavailable("open_app needs a non-empty app name.")
    if len(raw) > 80:
        raise BackendUnavailable(
            "app name too long to launch; use open_url with a website URL "
            "- never pass a whole instruction as an app name")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise BackendUnavailable(
            "app name contains control characters; use open_url with a "
            "website URL instead")
    words = re.findall(r"[a-z]+", raw.lower())
    if len(raw.split()) > 6 or any(w in _APP_TASK_WORDS for w in words):
        raise BackendUnavailable(
            f"app name {raw[:60]!r} looks like a sentence, not an app; "
            "use open_url with a website URL instead")
    return raw


def _spawn_detached(argv: list[str]) -> None:
    """Start a GUI program detached without a shell; never wait on it."""
    try:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        _log_action_event(
            "spawn_failed", {"program": argv[0] if argv else None,
                             "error": _error_text(exc)},
            level=logging.WARNING)
        raise BackendUnavailable(
            f"required program not found: {argv[0]}") from exc
    except OSError as exc:
        _log_action_event(
            "spawn_failed", {"program": argv[0] if argv else None,
                             "error": _error_text(exc)},
            level=logging.WARNING)
        raise BackendUnavailable(
            f"could not launch {argv[0]}: {exc}") from exc
    if _logging_active():
        _log_action_event(
            "process_spawned",
            {"program": argv[0] if argv else None,
             "argc": len(argv), "detached": True})


def _open_url(url: str) -> None:
    """Open *url* in a browser/launcher using argv only (never a shell).

    Prefers Chrome/Chromium-family binaries with ``--new-window URL``;
    falls back to xdg-open / gio open / webbrowser only when no preferred
    browser binary is installed.
    """
    url = validate_url(url)
    safe_url = _safe_url_for_log(url)
    _log_action_event("open_url", {"url": safe_url})
    browser = None
    for name in _BROWSER_CANDIDATES:
        path = shutil.which(name)
        if path:
            browser = path
            break
    if browser:
        _log_action_event(
            "browser_selected",
            {"method": "chrome_binary", "binary": browser,
             "url": safe_url})
        try:
            _spawn_detached([browser, "--new-window", url])
        except BackendUnavailable as exc:
            _log_action_event(
                "open_url_failed",
                {"method": "chrome_binary", "binary": browser,
                 "url": safe_url, "error": _error_text(exc)},
                level=logging.WARNING)
            raise
        _log_action_event(
            "open_url_launched",
            {"method": "chrome_binary", "binary": browser,
             "url": safe_url, "status": "ok"})
        return
    _log_action_event(
        "browser_fallback",
        {"stage": "xdg-open",
         "reason": "no preferred browser binary found",
         "url": safe_url})
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        _log_action_event(
            "browser_selected",
            {"method": "xdg-open", "binary": xdg_open, "url": safe_url})
        try:
            _spawn_detached([xdg_open, url])
        except BackendUnavailable as exc:
            _log_action_event(
                "open_url_failed",
                {"method": "xdg-open", "binary": xdg_open,
                 "url": safe_url, "error": _error_text(exc)},
                level=logging.WARNING)
            raise
        _log_action_event(
            "open_url_launched",
            {"method": "xdg-open", "binary": xdg_open,
             "url": safe_url, "status": "ok"})
        return
    _log_action_event(
        "browser_fallback",
        {"stage": "gio", "reason": "xdg-open not found", "url": safe_url})
    gio = shutil.which("gio")
    if gio:
        _log_action_event(
            "browser_selected",
            {"method": "gio", "binary": gio, "url": safe_url})
        try:
            _spawn_detached([gio, "open", url])
        except BackendUnavailable as exc:
            _log_action_event(
                "open_url_failed",
                {"method": "gio", "binary": gio, "url": safe_url,
                 "error": _error_text(exc)},
                level=logging.WARNING)
            raise
        _log_action_event(
            "open_url_launched",
            {"method": "gio", "binary": gio, "url": safe_url,
             "status": "ok"})
        return
    _log_action_event(
        "browser_fallback",
        {"stage": "webbrowser",
         "reason": "no chrome/xdg-open/gio launcher found",
         "url": safe_url})
    try:
        opened = bool(webbrowser.open(url, new=2))
    except Exception as exc:
        _log_action_event(
            "open_url_failed",
            {"method": "webbrowser", "url": safe_url,
             "error": _error_text(exc)},
            level=logging.WARNING)
        raise BackendUnavailable(
            f"could not open URL in default browser: {exc}") from exc
    if not opened:
        _log_action_event(
            "open_url_failed",
            {"method": "webbrowser", "url": safe_url,
             "error": "no browser or URL launcher found"},
            level=logging.WARNING)
        raise BackendUnavailable(
            "no browser or URL launcher found (tried google-chrome, "
            "chromium, chromium-browser, brave-browser, microsoft-edge, "
            "xdg-open, gio)")
    _log_action_event(
        "open_url_launched",
        {"method": "webbrowser", "url": safe_url, "status": "ok"})


def _browser_binary_for_app(app: str) -> str | None:
    if str(app).strip().lower() not in _BROWSER_APP_ALIASES:
        return None
    for name in _BROWSER_CANDIDATES:
        path = shutil.which(name)
        if path:
            return path
    return None


_LIBREOFFICE_MODES = {
    "libreoffice": (),
    "libreoffice writer": ("--writer",),
    "libreoffice calc": ("--calc",),
    "libreoffice impress": ("--impress",),
}


_EVINCE_NAMES = frozenset({
    "evince", "document viewer", "document viewer (evince)",
    "pdf viewer", "org.gnome.evince", "org.gnome.evince.desktop",
})


def _launch_evince(raw: str, on_phase=None) -> bool:
    """Launch Evince directly (no .desktop file is installed on this host)."""
    key = " ".join(str(raw or "").strip().lower().split())
    if key not in _EVINCE_NAMES:
        return False
    exe = shutil.which("evince")
    if not exe:
        return False
    _log_action_event(
        "open_app", {"app": raw, "route": "evince_binary", "binary": exe})
    _spawn_detached([exe])
    if on_phase is not None:
        on_phase("after")
    _log_action_event(
        "open_app_launched",
        {"app": raw, "route": "evince_binary", "status": "ok"})
    return True


def _launch_libreoffice_norestore(raw: str, on_phase=None) -> bool:
    """Launch LibreOffice with --norestore so stale recovery dialogs from
    prior crashes do not block new documents (and recovery data is untouched).

    Returns True when a LibreOffice binary was found and spawned.
    """
    key = " ".join(str(raw or "").strip().lower().split())
    if key not in _LIBREOFFICE_MODES:
        return False
    office = shutil.which("soffice") or shutil.which("libreoffice")
    if not office:
        return False
    argv = [office, "--norestore", "--nologo",
            *_LIBREOFFICE_MODES[key]]
    _log_action_event(
        "open_app", {"app": raw, "route": "libreoffice_norestore",
                     "argv": argv[1:]})
    _spawn_detached(argv)
    if on_phase is not None:
        on_phase("after")
    _log_action_event(
        "open_app_launched",
        {"app": raw, "route": "libreoffice_norestore", "status": "ok"})
    return True


def _launch_app(app, on_phase=None) -> str:
    """Launch a desktop app or fall back to opening its website URL.

    ``on_phase`` is called with "before" before any launch attempt and
    "after" once an app or browser was started (for focus polling).
    Returns "app" or "url"; raises BackendUnavailable with a concise
    message listing tried candidates and suggesting open_url.
    """
    raw = str(app).strip()
    if not raw:
        raise BackendUnavailable("open_app needs a non-empty app name.")
    direct_url = _app_url_target(raw, allow_known=False)
    if direct_url:
        _log_action_event(
            "open_app",
            {"app": raw, "route": "url", "url": _safe_url_for_log(direct_url)})
        _open_url(direct_url)
        return "url"
    raw = _validate_app_launch_name(raw)
    errors: list[str] = []
    candidates = _app_candidates(raw)
    if on_phase is not None:
        on_phase("before")
    try:
        if _launch_evince(raw, on_phase):
            return "app"
        if _launch_libreoffice_norestore(raw, on_phase):
            return "app"
    except BackendUnavailable as exc:
        errors.append(str(exc))
        _log_action_event(
            "open_app_fallback",
            {"app": raw, "stage": "libreoffice_norestore",
             "next": "gtk-launch", "error": _error_text(exc)},
            level=logging.WARNING)
    if shutil.which("gtk-launch"):
        _log_action_event(
            "open_app",
            {"app": raw, "route": "gtk-launch", "candidates": candidates})
        try:
            _gtk_launch(raw)
            if on_phase is not None:
                on_phase("after")
            _log_action_event(
                "open_app_launched",
                {"app": raw, "route": "gtk-launch", "status": "ok"})
            return "app"
        except BackendUnavailable as exc:
            errors.append(str(exc))
            _log_action_event(
                "open_app_fallback",
                {"app": raw, "stage": "gtk-launch", "next": "browser_binary",
                 "error": _error_text(exc)},
                level=logging.WARNING)
    else:
        errors.append("gtk-launch not found")
        _log_action_event(
            "open_app_fallback",
            {"app": raw, "stage": "gtk-launch", "next": "browser_binary",
             "reason": "gtk-launch not found"})
    # Browser app names: launch the browser binary directly when
    # gtk-launch/desktop id is unavailable or failed.
    browser = _browser_binary_for_app(raw)
    if browser:
        _log_action_event(
            "browser_selected",
            {"method": "app_browser_binary", "binary": browser, "app": raw})
        try:
            _spawn_detached([browser, "--new-window"])
            if on_phase is not None:
                on_phase("after")
            _log_action_event(
                "open_app_launched",
                {"app": raw, "route": "browser_binary",
                 "binary": browser, "status": "ok"})
            return "app"
        except BackendUnavailable as exc:
            errors.append(str(exc))
            _log_action_event(
                "open_app_fallback",
                {"app": raw, "stage": "browser_binary", "next": "url",
                 "error": _error_text(exc)},
                level=logging.WARNING)
    url = _app_url_target(raw, allow_known=True)
    if url:
        _log_action_event(
            "open_app_fallback",
            {"app": raw, "route": "url",
             "url": _safe_url_for_log(url)})
        try:
            _open_url(url)
            if on_phase is not None:
                on_phase("after")
            return "url"
        except BackendUnavailable as exc:
            errors.append(f"browser fallback failed: {exc}")
            _log_action_event(
                "open_app_failed",
                {"app": raw, "route": "url",
                 "error": _error_text(exc)},
                level=logging.WARNING)
    detail = f" ({errors[-1]})" if errors else ""
    _log_action_event(
        "open_app_failed",
        {"app": raw, "errors": [_error_text(e) for e in errors[-5:]],
         "candidates": candidates},
        level=logging.WARNING)
    raise BackendUnavailable(
        f"could not launch app {raw!r} (tried {', '.join(candidates)})"
        f"{detail}; use open_url with a website URL instead")


def _gtk_launch(app) -> None:
    """Launch via gtk-launch, trying each candidate desktop id.

    gtk-launch can stay alive for ~30s on this desktop while the app
    starts (live: every Nemo/xed open_app stalled exactly 30s waiting
    for the subprocess timeout).  Wait briefly for a fast error (invalid
    desktop id), then detach and let the caller's focus poll find the
    app's window.
    """
    if not shutil.which("gtk-launch"):
        raise BackendUnavailable("gtk-launch not found; cannot launch apps.")
    candidates = _app_candidates(app)
    errors = []
    for cand in candidates:
        try:
            proc = subprocess.Popen(
                ["gtk-launch", cand],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise BackendUnavailable("gtk-launch not found; cannot launch apps.")
        except OSError as exc:
            errors.append(f"gtk-launch failed to start: {exc}")
            continue
        try:
            rc = proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            # App launch is in progress; reap the helper in the
            # background instead of blocking ~30s in the action loop.
            threading.Thread(target=proc.wait, daemon=True).start()
            return
        if rc == 0:
            return
        errors.append(f"gtk-launch failed ({rc}) for {cand}")
    detail = f" ({errors[-1]})" if errors else ""
    raise BackendUnavailable(
        f"gtk-launch: no such application {app!r} (tried {candidates})"
        f"{detail}")


_KEY_ALIASES = {
    "tab": "Tab", "enter": "Return", "return": "Return",
    "escape": "Escape", "esc": "Escape", "home": "Home", "end": "End",
    "pageup": "Prior", "pagedown": "Next",
    "page_up": "Prior", "page_down": "Next",
    "space": "space", "spacebar": "space",
    "backspace": "BackSpace", "back_space": "BackSpace", "bksp": "BackSpace",
    "delete": "Delete", "del": "Delete", "insert": "Insert", "ins": "Insert",
    "left": "Left", "right": "Right", "up": "Up", "down": "Down",
}


def _normalize_key(name) -> str:
    """Canonical X11 keysym for a model-supplied key name: known
    names map case-insensitively (TAB->Tab, ENTER->Return — the
    uppercase forms silently no-op in xdotool and mangled live
    spreadsheet entry); F-keys uppercased; single chars pass through."""
    s = str(name)
    low = s.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if re.match(r"^f([1-9]|1[0-9]|2[0-4])$", low):
        return low.upper()
    return s


_X11_MOD_KEYSYMS = {
    "shift": (0xFFE1, 0xFFE2),
    "ctrl": (0xFFE3, 0xFFE4),
    "alt": (0xFFE9, 0xFFEA),
    "super": (0xFFEB, 0xFFEC),
    "meta": (0xFFE7, 0xFFE8),
    "altgr": (0xFE03, 0xFF7E),
}


def _x11_modifier_pressed(ignore_names=()) -> bool:
    """Query X11's keyboard map for any pressed modifier key.

    Returns False when X11/ctypes/display is unavailable (safe guard).
    ``ignore_names`` lets an agent's own tracked held modifier not count as
    user takeover.  Uses stdlib ctypes against libX11 (XQueryKeymap).
    """
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import ctypes
        try:
            x11 = ctypes.CDLL("libX11.so.6")
        except OSError:
            x11 = ctypes.CDLL("libX11.so")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        try:
            x11.XKeysymToKeycode.restype = ctypes.c_ubyte
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XQueryKeymap.restype = ctypes.c_int
            x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            keys = ctypes.create_string_buffer(32)
            x11.XQueryKeymap(dpy, keys)
            raw = keys.raw
            ignored = {str(n).strip().lower() for n in ignore_names}
            ignore_groups = set()
            for name in ignored:
                if "ctrl" in name or "control" in name:
                    ignore_groups.add("ctrl")
                elif "shift" in name:
                    ignore_groups.add("shift")
                elif "alt" in name or "option" in name or "level3" in name:
                    ignore_groups.add("alt")
                    ignore_groups.add("altgr")
                elif any(tok in name for tok in ("super", "meta", "win", "cmd")):
                    ignore_groups.add("super")
                    ignore_groups.add("meta")
            for group, syms in _X11_MOD_KEYSYMS.items():
                if group in ignore_groups:
                    continue
                for sym in syms:
                    code = int(x11.XKeysymToKeycode(dpy, sym))
                    if code and (raw[code >> 3] & (1 << (code & 7))):
                        return True
            return False
        finally:
            try:
                x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
                x11.XCloseDisplay(dpy)
            except Exception:
                pass
    except Exception:
        return False


class SyntheticInputBackend:
    """Simulated desktop: records actions, tracks a pointer, can be 'taken over'."""

    name = "synthetic"

    def __init__(self, width: int = 320, height: int = 200, windows=None):
        self.width, self.height = width, height
        self.pointer = (width // 2, height // 2)
        self.executed: list[Action] = []
        self.user_moved = False
        # Optional fake-window fixture for tests: list of {"id","title"}
        # dicts (or plain title strings). Empty by default.
        self.windows = list(windows or [])
        self.held_keys: list[str] = []
        self.held_buttons: list[int] = []
        self.last_cleanup_errors: list[Exception] = []

    def _record(self, action: Action) -> None:
        self.executed.append(action)
        if action.kind in ("move", "click", "double_click", "right_click", "drag"):
            if "x" in action.args and "y" in action.args:
                self.pointer = (action.args["x"], action.args["y"])

    def key_down(self, key):
        if key not in self.held_keys:
            self.held_keys.append(key)

    def key_up(self, key) -> bool:
        if key in self.held_keys:
            self.held_keys.remove(key)
            return True
        return False

    def mouse_down(self, button=1):
        if button not in self.held_buttons:
            self.held_buttons.append(button)

    def mouse_up(self, button=1) -> bool:
        if button in self.held_buttons:
            self.held_buttons.remove(button)
            return True
        return False

    def release_all(self) -> list[tuple[str, object]]:
        """Idempotently release any held buttons/keys (synthetic no-op)."""
        released: list[tuple[str, object]] = []
        for button in reversed(list(self.held_buttons)):
            self.mouse_up(button)
            released.append(("button", button))
        for key in reversed(list(self.held_keys)):
            self.key_up(key)
            released.append(("key", key))
        if _logging_active():
            _log_action_event(
                "release_all",
                {"backend": self.name, "released": released,
                 "error_count": 0},
                component="input_backend")
        return released

    def let_go(self) -> list[tuple[str, object]]:
        released = self.release_all()
        if _logging_active():
            _log_action_event(
                "let_go",
                {"backend": self.name, "released": released,
                 "error_count": 0},
                component="input_backend")
        return released

    def user_modifier_pressed(self) -> bool:
        return False

    def user_active(self) -> bool:
        return bool(getattr(self, "user_moved", False))

    def move(self, x, y): self._record(Action("move", {"x": x, "y": y}, self.name))
    def click(self, x, y): self._record(Action("click", {"x": x, "y": y}, self.name))
    def double_click(self, x, y): self._record(Action("double_click", {"x": x, "y": y}, self.name))
    def right_click(self, x, y): self._record(Action("right_click", {"x": x, "y": y}, self.name))
    def drag(self, x1, y1, x2, y2):
        self.mouse_down(1)
        try:
            self._record(Action("drag", {"x1": x1, "y1": y1,
                                          "x": x2, "y": y2}, self.name))
        finally:
            self.mouse_up(1)
    def scroll(self, direction, amount=3, x=None, y=None):
        self._record(Action("scroll", {"direction": direction, "amount": amount}, self.name))
    def type_text(self, text): self._record(Action("type", {"text": text}, self.name))
    def press_key(self, keys):
        pressed = []
        try:
            for key in keys:
                self.key_down(key)
                pressed.append(key)
            self._record(Action("key", {"keys": list(keys)}, self.name))
        finally:
            for key in reversed(pressed):
                self.key_up(key)
    def open_app(self, app):
        raw = str(app).strip()
        target = _app_url_target(raw, allow_known=False)
        if target:
            self.open_url(target)
            return
        self._record(Action("open_app", {"app": app}, self.name))

    def open_url(self, url):
        normalized = validate_url(url)
        self._record(Action("open_url", {"url": normalized}, self.name))

    def send_message(self, text):
        self._record(Action("send_message", {"text": text}, self.name))
    def delete_file(self, target):
        # Synthetic only: records intent, touches nothing on disk.
        self._record(Action("delete_file", {"target": target}, self.name))
    def activate_window(self, title):
        self._record(Action("activate_window", {"title": str(title)}, self.name))

    def list_windows(self):
        out = []
        for w in self.windows:
            if isinstance(w, dict):
                out.append({"id": str(w.get("id", "")),
                            "title": str(w.get("title", ""))})
            else:
                out.append({"id": str(w), "title": str(w)})
        return out

    def get_pointer(self):
        return self.pointer

    def simulate_user_move(self, x: int, y: int) -> None:
        """Test/demo hook: the human grabs the mouse."""
        self.pointer = (x, y)
        self.user_moved = True


class X11InputBackend:
    name = "x11"

    def __init__(self):
        if not os.environ.get("DISPLAY"):
            raise BackendUnavailable("X11 input requires DISPLAY to be set.")
        if not shutil.which("xdotool"):
            raise BackendUnavailable(
                "xdotool not found — install it for X11 input, or use "
                "--display-backend synthetic.")
        self.held_keys: list[str] = []
        self.held_buttons: list[int] = []
        self.last_cleanup_errors: list[Exception] = []
        self.user_moved = False

    # Window we believe should receive keyboard input (set by launch
    # focus / tracked after pointer clicks); type/key re-activate it
    # when another window came front mid-task (live focus drift).
    _expected_window = None

    def _ensure_held_state(self) -> None:
        # Tests construct via object.__new__ to bypass env checks.
        if not hasattr(self, "held_keys"):
            self.held_keys = []
        if not hasattr(self, "held_buttons"):
            self.held_buttons = []
        if not hasattr(self, "last_cleanup_errors"):
            self.last_cleanup_errors = []

    def _track_key_down(self, key) -> None:
        self._ensure_held_state()
        if key not in self.held_keys:
            self.held_keys.append(key)

    def _track_key_up(self, key) -> None:
        self._ensure_held_state()
        if key in self.held_keys:
            self.held_keys.remove(key)

    def _track_button_down(self, button) -> None:
        self._ensure_held_state()
        if button not in self.held_buttons:
            self.held_buttons.append(button)

    def _track_button_up(self, button) -> None:
        self._ensure_held_state()
        if button in self.held_buttons:
            self.held_buttons.remove(button)

    def key_down(self, key):
        norm = _normalize_key(key)
        _run(["xdotool", "keydown", norm])
        self._track_key_down(str(key))

    def key_up(self, key) -> bool:
        norm = _normalize_key(key)
        try:
            _run(["xdotool", "keyup", norm])
        finally:
            self._track_key_up(str(key))
        return True

    def mouse_down(self, button=1):
        _run(["xdotool", "mousedown", str(int(button))])
        self._track_button_down(int(button))

    def mouse_up(self, button=1) -> bool:
        try:
            _run(["xdotool", "mouseup", str(int(button))])
        finally:
            self._track_button_up(int(button))
        return True

    def release_all(self) -> list[tuple[str, object]]:
        """Idempotently release tracked held buttons/keys via xdotool.

        Best-effort cleanup: attempts every release even if one fails and
        clears held state so a second call is a safe no-op.  (Untracked
        server-side grabs are not probed here; XTest/XQueryKeymap is used
        only for the read-only user-modifier guard.)
        """
        self._ensure_held_state()
        released: list[tuple[str, object]] = []
        errors: list[Exception] = []
        buttons = list(self.held_buttons)
        keys = list(self.held_keys)
        self.held_buttons.clear()
        self.held_keys.clear()
        for button in reversed(buttons):
            try:
                _run(["xdotool", "mouseup", str(int(button))])
            except Exception as exc:
                errors.append(exc)
            released.append(("button", button))
        for key in reversed(keys):
            try:
                _run(["xdotool", "keyup", _normalize_key(key)])
            except Exception as exc:
                errors.append(exc)
            released.append(("key", key))
        self.last_cleanup_errors = errors
        if _logging_active():
            _log_action_event(
                "release_all",
                {"backend": self.name, "released": released,
                 "error_count": len(errors),
                 "errors": [_error_text(e) for e in errors[:5]]},
                level=(logging.WARNING if errors else logging.DEBUG),
                component="input_backend")
        return released

    def let_go(self) -> list[tuple[str, object]]:
        released = self.release_all()
        if _logging_active():
            _log_action_event(
                "let_go",
                {"backend": self.name, "released": released,
                 "error_count": len(self.last_cleanup_errors),
                 "errors": [_error_text(e)
                            for e in self.last_cleanup_errors[:5]]},
                component="input_backend")
        return released

    def user_modifier_pressed(self) -> bool:
        """True if a human-held modifier is down (False if X unavailable)."""
        self._ensure_held_state()
        try:
            return _x11_modifier_pressed(self.held_keys)
        except Exception:
            return False

    def user_active(self) -> bool:
        return bool(getattr(self, "user_moved", False)) or self.user_modifier_pressed()

    def _active_window_id(self):
        try:
            r = subprocess.run(["xdotool", "getactivewindow"],
                               capture_output=True, text=True, timeout=10,
                               stdin=subprocess.DEVNULL, check=True)
            return r.stdout.strip() or None
        except Exception:
            return None

    def _xprop_window(self, win_id, prop: str) -> str:
        try:
            r = subprocess.run(
                ["xprop", "-id", str(win_id), prop],
                capture_output=True, text=True, timeout=3,
                stdin=subprocess.DEVNULL)
            if r.returncode == 0:
                return r.stdout.strip()
        except Exception:
            pass
        return ""

    def _window_pid(self, win_id) -> str:
        try:
            r = subprocess.run(
                ["xdotool", "getwindowpid", str(win_id)],
                capture_output=True, text=True, timeout=3,
                stdin=subprocess.DEVNULL)
            if r.returncode == 0:
                return r.stdout.strip() or ""
        except Exception:
            pass
        return ""

    @staticmethod
    def _parse_xid(value: str):
        m = re.search(r"0x[0-9a-fA-F]+", str(value or ""))
        if not m:
            return None
        try:
            return int(m.group(0), 16)
        except ValueError:
            return None

    def _same_app_or_dialog(self, active, expected) -> bool:
        """True when active is a dialog/other window of the expected app.

        Live Evince flow: Ctrl+O opens an ``Open Document`` dialog (separate
        X11 window, same PID/class, WM_TRANSIENT_FOR the parent).  Reactivating
        the parent on the next key steals focus from the dialog and the PDF
        chooser path breaks.  Same-app focus drift should be adopted instead
        of yanked back.
        """
        if not active or not expected:
            return False
        if str(active) == str(expected):
            return True
        active_id = str(active)
        expected_id = str(expected)
        transient = self._parse_xid(
            self._xprop_window(active_id, "WM_TRANSIENT_FOR"))
        try:
            expected_xid = int(expected_id, 0)
        except Exception:
            expected_xid = None
        if transient is not None and expected_xid is not None:
            if transient == expected_xid:
                return True
        apid = self._window_pid(active_id)
        epid = self._window_pid(expected_id)
        if apid and epid and apid == epid:
            return True
        acls = self._xprop_window(active_id, "WM_CLASS")
        ecls = self._xprop_window(expected_id, "WM_CLASS")
        if acls and ecls and acls == ecls:
            return True
        return False

    def _ensure_focus(self) -> None:
        exp = getattr(self, "_expected_window", None)
        if not exp:
            return
        try:
            active = self._active_window_id()
        except Exception:
            active = None
        if active is None or str(active) == str(exp):
            return
        if self._same_app_or_dialog(active, exp):
            # A dialog or another window of the same app took focus (e.g.
            # Ctrl+O file chooser).  Follow it instead of stealing back.
            self._expected_window = active
            return
        # If the expected window was closed (e.g. dialog finished and focus
        # returned to a re-created window), follow the current focus rather
        # than hammering a dead X11 id.
        try:
            visible = {str(w) for w in self._visible_window_ids()}
        except Exception:
            visible = set()
        if visible and str(exp) not in visible:
            self._expected_window = active
            return
        activated = self._activate_window(exp)
        if activated is False:
            try:
                active_after = self._active_window_id()
            except Exception:
                active_after = None
            if active_after is not None and str(active_after) != str(exp):
                raise BackendUnavailable(
                    f"could not focus window {exp} (active is {active_after})")

    def _track_focus(self) -> None:
        try:
            active = self._active_window_id()
        except Exception:
            active = None
        if active:
            self._expected_window = active

    def move(self, x, y): _run(["xdotool", "mousemove", str(x), str(y)])
    def click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "1"])
        self._track_focus()
    def double_click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", "2", "1"])
        self._track_focus()
    def right_click(self, x, y):
        _run(["xdotool", "mousemove", str(x), str(y), "click", "3"])
        self._track_focus()
    def drag(self, x1, y1, x2, y2):
        # Stream intermediate motions with settle delays (live-proven
        # under Xvfb+openbox): a single jump in one xdotool invocation
        # does not engage the WM titlebar drag grab.
        # OPENSKYDIVE_X11_DRAG_ALT=1 holds Alt during the drag for WMs
        # without a titlebar Move binding (Alt+client drag moves the
        # window); off by default to preserve in-app drag semantics.
        # try/finally guarantees mouseup (and Alt keyup) even if a later
        # motion/sleep fails or a preemption interrupts the drag.
        alt = os.environ.get("OPENSKYDIVE_X11_DRAG_ALT") == "1"
        self._ensure_held_state()
        pressed_button = False
        pressed_alt = False
        failed = False
        try:
            _run(["xdotool", "mousemove", str(x1), str(y1)])
            time.sleep(0.15)
            if alt:
                _run(["xdotool", "keydown", "alt"])
                self._track_key_down("alt")
                pressed_alt = True
            _run(["xdotool", "mousedown", "1"])
            self._track_button_down(1)
            pressed_button = True
            time.sleep(0.06)
            steps = max(3, max(abs(x2 - x1), abs(y2 - y1)) // 20)
            for i in range(1, steps + 1):
                _run(["xdotool", "mousemove",
                      str(x1 + (x2 - x1) * i // steps),
                      str(y1 + (y2 - y1) * i // steps)])
                time.sleep(0.025)
            time.sleep(0.18)
        except BaseException:
            failed = True
            raise
        finally:
            errors: list[Exception] = []
            if pressed_button:
                try:
                    _run(["xdotool", "mouseup", "1"])
                except Exception as exc:
                    errors.append(exc)
                self._track_button_up(1)
            if pressed_alt:
                try:
                    _run(["xdotool", "keyup", "alt"])
                except Exception as exc:
                    errors.append(exc)
                self._track_key_up("alt")
            if errors:
                self.last_cleanup_errors = errors
                if not failed:
                    raise errors[0]
        self._track_focus()
    def scroll(self, direction, amount=3, x=None, y=None):
        btn = "4" if direction == "up" else "5"
        _run(["xdotool", "click", "--repeat", str(int(amount)), btn])
        self._track_focus()
    def type_text(self, text):
        self._ensure_focus()
        _run(["xdotool", "type", "--clearmodifiers", "--", text])
    def press_key(self, keys):
        self._ensure_focus()
        normalized = [_normalize_key(k) for k in keys]
        n_escape = sum(1 for k in normalized if k == "Escape")
        if n_escape:
            try:
                from .stop import note_agent_escape_presses
                note_agent_escape_presses(n_escape)
            except Exception:
                pass
        try:
            _run(["xdotool", "key", "+".join(normalized)])
        except BaseException:
            # xdotool normally sends press+release atomically; on a failed
            # run best-effort lift any key that may have gone down.
            for key in reversed(normalized):
                try:
                    _run(["xdotool", "keyup", key])
                except Exception:
                    pass
            raise
    def _search_class_windows(self, token: str) -> list[str]:
        try:
            r = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--class", token],
                capture_output=True, text=True, timeout=3,
                stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return []
            return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            return []

    def _window_title(self, wid) -> str:
        try:
            r = subprocess.run(
                ["xdotool", "getwindowname", str(wid)],
                capture_output=True, text=True, timeout=2,
                stdin=subprocess.DEVNULL)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    def _find_app_window(self, app) -> str | None:
        """Best existing visible window for a running application."""
        tokens = _app_match_tokens(app)
        if not tokens:
            return None
        matches: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            for wid in self._search_class_windows(tok):
                if wid in seen:
                    continue
                seen.add(wid)
                try:
                    wm_class = self._xprop_window(wid, "WM_CLASS")
                except Exception:
                    wm_class = ""
                if not _class_matches_token(wm_class, tok):
                    continue
                title = self._window_title(wid)
                low = title.lower()
                if not low or low in ("desktop", "muffin guard window"):
                    continue
                matches.append(wid)
        if matches:
            try:
                active = self._active_window_id()
            except Exception:
                active = None
            if active and active in matches:
                return active
            return matches[0]
        # Fallback: whole-word title match for apps whose WM_CLASS is
        # unusual. Word boundaries avoid "calc" matching "Calculator".
        try:
            windows = self.list_windows()
        except Exception:
            windows = []
        for w in windows:
            low = str(w.get("title", "")).lower()
            if not low or low in ("desktop", "muffin guard window"):
                continue
            for tok in tokens:
                if len(tok) >= 4 and re.search(
                        rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])",
                        low):
                    return str(w.get("id"))
        return None

    def _visible_window_ids(self) -> list[str]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "."],
                               capture_output=True, text=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return []
            return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            return []

    def _activate_window(self, win_id):
        # No --sync: xdotool can block up to 10s waiting for a compositor
        # focus change that never reports back on busy desktops.  Poll
        # briefly instead: activation completion is asynchronous and the
        # next keystroke must not race ahead into the previously active app.
        target = str(win_id)
        for _ in range(2):
            for argv in (["xdotool", "windowactivate", target],
                         ["xdotool", "windowraise", target]):
                try:
                    subprocess.run(argv, capture_output=True, text=True,
                                   timeout=2, stdin=subprocess.DEVNULL,
                                   check=True)
                except Exception:
                    pass
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                try:
                    active = self._active_window_id()
                except Exception:
                    active = None
                if active is not None and str(active) == target:
                    return True
                time.sleep(0.05)
        return False

    def list_windows(self) -> list[dict]:
        """Visible windows as {"id", "title"} dicts (stable X11 ids,
        better handles than titles alone). Per-window failures skip that
        entry — never raise.

        Prefer ``wmctrl -l`` when available: one ~3 ms call instead of
        xdotool search + one getwindowname subprocess per window (~60 ms
        with many windows), which matters because wait conditions poll
        this repeatedly. Fall back to xdotool when wmctrl is absent or
        fails (e.g. minimal X11 sessions).
        """
        try:
            r = subprocess.run(
                ["wmctrl", "-l"], capture_output=True, text=True,
                timeout=2, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and r.stdout.strip():
                out = []
                for line in r.stdout.splitlines():
                    parts = line.split(None, 3)
                    if len(parts) < 4:
                        continue
                    wid, title = parts[0], parts[3].strip()
                    if not title:
                        continue
                    try:
                        wid = str(int(wid, 16))
                    except ValueError:
                        pass
                    out.append({"id": wid, "title": title})
                if out:
                    return out
        except Exception:
            pass
        try:
            r = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", ".*"],
                capture_output=True, text=True, timeout=10,
                stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                return []
            ids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            return []
        out = []
        for wid in ids:
            try:
                nr = subprocess.run(
                    ["xdotool", "getwindowname", str(wid)],
                    capture_output=True, text=True, timeout=10,
                    stdin=subprocess.DEVNULL)
                title = nr.stdout.strip() if nr.returncode == 0 else ""
            except Exception:
                continue
            if title:
                out.append({"id": str(wid), "title": title})
        return out

    def activate_window(self, title):
        """Fuzzy title match: first visible window whose title
        contains `title` (case-insensitive substring) is activated
        and remembered as the expected (keyboard-focus) window."""
        needle = str(title or "").strip().lower()
        if not needle:
            raise BackendUnavailable("activate_window needs a window title.")
        for w in self.list_windows():
            if needle in w["title"].lower():
                self._activate_window(w["id"])
                self._expected_window = w["id"]
                return w["id"]
        raise BackendUnavailable(
            f"no visible window title matches {title!r}")

    def _dismiss_impress_template_dialog(self, timeout: float = 6.0) -> bool:
        """Close LibreOffice Impress's startup 'Select a Template' dialog.

        The gallery is a separate window; Escape sent to the main Impress
        window can leave it open, and later clicks/typing can select/open a
        template (live real61/real62 loaded Yellow Idea unexpectedly). Wait
        for the dialog window by title, focus it explicitly, send Escape, and
        confirm it disappeared.
        """
        deadline = time.monotonic() + max(0.1, float(timeout))
        dialog_id = None
        while time.monotonic() < deadline:
            try:
                for w in self.list_windows():
                    if "select a template" in str(
                            w.get("title", "")).lower():
                        dialog_id = w.get("id")
                        break
            except Exception:
                pass
            if dialog_id:
                break
            time.sleep(_WINDOW_POLL_INTERVAL_S)
        if not dialog_id:
            return False
        # Close via WM_DELETE/windowclose instead of injected Escape: the
        # session's global Esc-Esc watcher grabs/replays Escape, so an
        # injected Escape inside open_app did not reliably reach this dialog
        # (live CLI tests left the gallery open and opened Yellow Idea).
        for _attempt in range(4):
            try:
                still = any(
                    str(w.get("id")) == str(dialog_id)
                    for w in self.list_windows())
            except Exception:
                return True
            if not still:
                return True
            try:
                _run(["xdotool", "windowclose", str(dialog_id)])
            except Exception:
                pass
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                try:
                    still = any(
                        str(w.get("id")) == str(dialog_id)
                        for w in self.list_windows())
                except Exception:
                    return True
                if not still:
                    return True
                time.sleep(0.1)
        return False

    def _focus_new_window(self, before, attempts: int = 40) -> bool:
        """Poll for a window that appeared after launch and activate
        it (new windows can stay behind fullscreen/chrome windows on
        a busy desktop — live Calc flow failed exactly this way)."""
        for _ in range(attempts):
            new = [w for w in self._visible_window_ids() if w not in before]
            if new:
                self._activate_window(new[-1])
                self._expected_window = new[-1]
                return True
            time.sleep(_WINDOW_POLL_INTERVAL_S)
        return False

    def _browser_window_id(self):
        try:
            for w in self.list_windows():
                title = str(w.get("title", "")).lower()
                if any(name in title for name in (
                        "google chrome", "chromium", "firefox", "brave",
                        "microsoft edge", "vivaldi", "opera")):
                    return w.get("id")
        except Exception:
            pass
        return None

    def open_url(self, url):
        try:
            before = set(self._visible_window_ids())
        except Exception:
            before = set()
        _open_url(url)
        # xdg-open often reuses an existing browser window that stays behind
        # the terminal; raise the browser so the opened page is what the
        # planner/verifier sees next (avoids a wasted verification retry).
        deadline = time.monotonic() + 2.5
        target = None
        fallback = None
        while time.monotonic() < deadline:
            try:
                new = [w for w in self._visible_window_ids() if w not in before]
            except Exception:
                new = []
            if new:
                target = new[-1]
                break
            if fallback is None:
                fallback = self._browser_window_id()
            time.sleep(0.1)
        target = target or fallback
        if target:
            try:
                self._activate_window(target)
                self._expected_window = target
            except Exception:
                pass

    def open_app(self, app):
        # Prefer focusing an already-running app window instead of launching
        # a duplicate instance (live: Calculator/Nemo allow multiple windows,
        # so gtk-launch created a second blank window while private capture
        # stayed bound to the old instance).
        try:
            existing_now = self._find_app_window(app)
        except Exception:
            existing_now = None
        if existing_now:
            try:
                self._activate_window(existing_now)
                self._expected_window = existing_now
                return
            except Exception:
                pass
        state = {"before": None, "existing": None}

        def on_phase(phase):
            if phase == "before":
                state["before"] = set(self._visible_window_ids())
                try:
                    state["existing"] = self._find_app_window(app)
                except Exception:
                    state["existing"] = None
            else:
                before = state["before"]
                if before is None:
                    return
                existing = state["existing"]
                # Give a new window a brief look; if the app was already
                # running (no new window appears) re-activate its existing
                # window instead of failing focus after a 5s poll.
                target = None
                try:
                    for _ in range(10 if existing else 50):
                        new = [w for w in self._visible_window_ids()
                               if w not in before]
                        if new:
                            target = new[-1]
                            break
                        time.sleep(_WINDOW_POLL_INTERVAL_S)
                except Exception:
                    pass
                if target is None:
                    try:
                        visible = set(self._visible_window_ids())
                    except Exception:
                        visible = set()
                    if existing and (not visible or existing in visible):
                        target = existing
                    else:
                        try:
                            target = self._find_app_window(app)
                        except Exception:
                            target = None
                if target:
                    try:
                        self._activate_window(target)
                        self._expected_window = target
                    except Exception:
                        pass
                else:
                    # Focus is best-effort; don't keep a stale target from a
                    # previous app when the launched window was not detected.
                    try:
                        self._track_focus()
                    except Exception:
                        pass

        _launch_app(app, on_phase)
        _app_low = str(app or "").lower()
        if "libreoffice" in _app_low and "impress" in _app_low:
            try:
                if self._dismiss_impress_template_dialog():
                    self._track_focus()
            except Exception:
                pass

    def send_message(self, text):
        self.type_text(text)
        self.press_key(("Return",))
    def delete_file(self, target):
        raise BackendUnavailable(
            "OpenSkydive never permanently deletes files automatically; "
            "the user confirmed action must be performed by the user.")
    def get_pointer(self):
        try:
            r = subprocess.run(["xdotool", "getmouselocation", "--shell"],
                               capture_output=True, text=True, timeout=5, check=True)
        except Exception:
            return None
        vals = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        try:
            return (int(vals["X"]), int(vals["Y"]))
        except (KeyError, ValueError):
            return None


class WaylandInputBackend:
    """Wayland via ydotool/wtype where the compositor permits (no fallthrough)."""

    name = "wayland"

    def __init__(self):
        if not os.environ.get("WAYLAND_DISPLAY"):
            raise BackendUnavailable(
                "Wayland input requires WAYLAND_DISPLAY (not set). Under "
                "Wayland, global input needs xdg-desktop-portal RemoteDesktop "
                "consent or compositor-permitted tools (ydotool/wtype); "
                "OpenSkydive does not bypass compositor security.")
        self.tool = next((t for t in ("ydotool", "wtype") if shutil.which(t)), None)
        self._vk = None
        self._ptr = None
        if self.tool is None:
            # Pure-Python virtual-keyboard fallback (no external binary);
            # connects lazily on first use and needs libxkbcommon then.
            self.tool = "wlvirtual"
        self.held_buttons: list[object] = []
        self.held_keys: list[object] = []
        self.last_cleanup_errors: list[Exception] = []
        self.user_moved = False

    def _ensure_held_state(self) -> None:
        if not hasattr(self, "held_buttons"):
            self.held_buttons = []
        if not hasattr(self, "held_keys"):
            self.held_keys = []
        if not hasattr(self, "last_cleanup_errors"):
            self.last_cleanup_errors = []

    def _track_button_down(self, button) -> None:
        self._ensure_held_state()
        if button not in self.held_buttons:
            self.held_buttons.append(button)

    def _track_button_up(self, button) -> None:
        self._ensure_held_state()
        if button in self.held_buttons:
            self.held_buttons.remove(button)

    def _track_key_down(self, key) -> None:
        self._ensure_held_state()
        if key not in self.held_keys:
            self.held_keys.append(key)

    def _track_key_up(self, key) -> None:
        self._ensure_held_state()
        if key in self.held_keys:
            self.held_keys.remove(key)

    def release_all(self) -> list[tuple[str, object]]:
        """Idempotently release tracked held buttons/keys/clients.

        For ydotool releases tracked buttons/keys with ``mouseup``/``keyup``;
        for the virtual pointer/keyboard clients delegates to their own
        idempotent ``release_all`` when available.  Safe no-op when idle.
        """
        self._ensure_held_state()
        released: list[tuple[str, object]] = []
        errors: list[Exception] = []
        buttons = list(self.held_buttons)
        keys = list(self.held_keys)
        self.held_buttons.clear()
        self.held_keys.clear()
        if self.tool == "ydotool":
            for button in reversed(buttons):
                try:
                    self._ydotool("mouseup", str(button))
                except Exception as exc:
                    errors.append(exc)
                released.append(("button", button))
            for key in reversed(keys):
                try:
                    self._ydotool("keyup", str(key))
                except Exception as exc:
                    errors.append(exc)
                released.append(("key", key))
        else:
            for button in reversed(buttons):
                released.append(("button", button))
            for key in reversed(keys):
                released.append(("key", key))
        for client_attr in ("_vk", "_ptr"):
            client = getattr(self, client_attr, None)
            if client is None:
                continue
            fn = getattr(client, "release_all", None)
            if callable(fn):
                try:
                    fn()
                except Exception as exc:
                    errors.append(exc)
        self.last_cleanup_errors = errors
        if _logging_active():
            _log_action_event(
                "release_all",
                {"backend": self.name, "tool": getattr(self, "tool", None),
                 "released": released, "error_count": len(errors),
                 "errors": [_error_text(e) for e in errors[:5]]},
                level=(logging.WARNING if errors else logging.DEBUG),
                component="input_backend")
        return released

    def let_go(self) -> list[tuple[str, object]]:
        released = self.release_all()
        if _logging_active():
            _log_action_event(
                "let_go",
                {"backend": self.name, "tool": getattr(self, "tool", None),
                 "released": released,
                 "error_count": len(self.last_cleanup_errors),
                 "errors": [_error_text(e)
                            for e in self.last_cleanup_errors[:5]]},
                component="input_backend")
        return released

    def user_modifier_pressed(self) -> bool:
        # Wayland has no portable global keymap query without portal consent.
        return False

    def user_active(self) -> bool:
        return bool(getattr(self, "user_moved", False))

    def _virtual(self):
        if self._vk is None:
            from .wlvirtual import WlVirtualKeyboardClient
            self._vk = WlVirtualKeyboardClient()
        return self._vk

    def _pointer(self):
        if self._ptr is None:
            from .wlpointer import WlVirtualPointerClient
            self._ptr = WlVirtualPointerClient()
        return self._ptr

    def _sway_drag(self, x1, y1, x2, y2) -> bool:
        """Sway IPC move fallback: find the container at (x1,y1) via
        get_tree and move it by the drag delta with relative moves
        (avoids sway's absolute-position titlebar offset)."""
        if not os.environ.get("SWAYSOCK") or not shutil.which("swaymsg"):
            return False
        try:
            out = subprocess.run(["swaymsg", "-t", "get_tree"],
                                 capture_output=True, text=True, timeout=15)
            tree = json.loads(out.stdout)
        except Exception:
            return False
        target = None

        def walk(n):
            nonlocal target
            rect = n.get("rect") or {}
            if (n.get("app_id")
                    and rect.get("x", 0) <= x1 < rect.get("x", 0) + rect.get("width", 0)
                    and rect.get("y", 0) <= y1 < rect.get("y", 0) + rect.get("height", 0)):
                area = rect.get("width", 0) * rect.get("height", 0)
                if target is None or area < target[1]:
                    target = (n["id"], area)
            for c in n.get("nodes", []):
                walk(c)
            for c in n.get("floating_nodes", []):
                walk(c)

        walk(tree)
        if target is None:
            return False
        cid = target[0]
        dx, dy = x2 - x1, y2 - y1
        cmds = []
        if dx > 0:
            cmds.append(f"[con_id={cid}] move right {dx} px")
        elif dx < 0:
            cmds.append(f"[con_id={cid}] move left {-dx} px")
        if dy > 0:
            cmds.append(f"[con_id={cid}] move down {dy} px")
        elif dy < 0:
            cmds.append(f"[con_id={cid}] move up {-dy} px")
        for cmd in cmds:
            try:
                r = subprocess.run(["swaymsg", cmd], capture_output=True,
                                   text=True, timeout=15)
                res = json.loads(r.stdout or "[]")
                if not res or not res[0].get("success"):
                    return False
            except Exception:
                return False
        return True

    def close(self) -> None:
        try:
            self.release_all()
        except Exception:
            pass
        if self._vk is not None:
            self._vk.close()
            self._vk = None
        if self._ptr is not None:
            self._ptr.close()
            self._ptr = None

    def _ydotool(self, *args, stdin_text=None):
        _run(["ydotool", *args], stdin_text=stdin_text)

    def move(self, x, y):
        if self.tool == "ydotool":
            self._ydotool("mousemove", "-x", str(x), "-y", str(y))
        else:
            self._pointer().motion_to(x, y)
    def click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC0")
        else:
            self._pointer().click_at(x, y)
    def double_click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC0", "0xC0")
        else:
            self._pointer().click_at(x, y, count=2)
    def right_click(self, x, y):
        if self.tool == "ydotool":
            self.move(x, y); self._ydotool("click", "0xC1")
        else:
            from .wlpointer import BTN_RIGHT
            self._pointer().click_at(x, y, button=BTN_RIGHT)
    def drag(self, x1, y1, x2, y2):
        if self.tool == "ydotool":
            self._ensure_held_state()
            self.move(x1, y1)
            pressed = False
            failed = False
            try:
                self._ydotool("mousedown", "0xC0")
                self._track_button_down("0xC0")
                pressed = True
                self.move(x2, y2)
            except BaseException:
                failed = True
                raise
            finally:
                errors: list[Exception] = []
                if pressed:
                    try:
                        self._ydotool("mouseup", "0xC0")
                    except Exception as exc:
                        errors.append(exc)
                    self._track_button_up("0xC0")
                if errors:
                    self.last_cleanup_errors = errors
                    if not failed:
                        raise errors[0]
        elif self._sway_drag(x1, y1, x2, y2):
            return
        else:
            self._pointer().drag(x1, y1, x2, y2)
    def scroll(self, direction, amount=3, x=None, y=None):
        if self.tool == "ydotool":
            self._ydotool("click", "0xC4" if direction == "up" else "0xC5")
        else:
            self._pointer().scroll(direction, amount)
    def type_text(self, text):
        if self.tool == "wlvirtual":
            self._virtual().type_text(text)
        elif self.tool == "ydotool":
            self._ydotool("type", stdin_text=text)  # text via stdin, never shell
        else:
            _run(["wtype", "-"], stdin_text=text)
    @staticmethod
    def _wtype_key_argv(keys) -> list[str]:
        """atx/wtype syntax (live-proven under sway):
        ``wtype -P Return -p Return`` for a plain key,
        ``wtype -M ctrl c -m ctrl`` for a modifier chord."""
        keys = [str(k) for k in keys]
        if len(keys) == 1:
            return ["wtype", "-P", keys[0], "-p", keys[0]]
        mods, key = keys[:-1], keys[-1]
        argv = ["wtype"]
        for m in mods:
            argv += ["-M", m]
        argv.append(key)
        for m in reversed(mods):
            argv += ["-m", m]
        return argv

    def press_key(self, keys):
        if self.tool == "wlvirtual":
            self._virtual().press_key(tuple(keys))
        elif self.tool == "ydotool":
            key_list = [str(k) for k in keys]
            try:
                self._ydotool("key", "+".join(key_list))
            except BaseException:
                for key in reversed(key_list):
                    try:
                        self._ydotool("keyup", key)
                    except Exception:
                        pass
                raise
        else:
            _run(self._wtype_key_argv(keys))
    def open_url(self, url):
        _open_url(url)

    def open_app(self, app):
        _launch_app(app)

    def send_message(self, text):
        self.type_text(text); self.press_key(("Return",))
    def delete_file(self, target):
        raise BackendUnavailable(
            "OpenSkydive never permanently deletes files automatically; "
            "the user must perform it.")
    def get_pointer(self):
        return None  # no portable Wayland pointer query; takeover via portal events
    def list_windows(self):
        # No portable Wayland window enumeration (compositor-specific
        # IPC only, e.g. sway get_tree) — unsupported, like delete_file.
        raise BackendUnavailable(
            "Wayland window listing is not supported: no portable "
            "compositor-independent window enumeration API.")
    def activate_window(self, title):
        raise BackendUnavailable(
            "Wayland window activation is not supported: no portable "
            "compositor-independent window-focus API.")


def resolve_input_backend(kind: str):
    kind = (kind or "auto").lower()
    if kind == "synthetic":
        return SyntheticInputBackend(), "synthetic"
    if kind == "x11":
        return X11InputBackend(), "x11 (xdotool)"
    if kind == "wayland":
        return WaylandInputBackend(), "wayland (ydotool/wtype)"
    if kind == "auto":
        if os.environ.get("WAYLAND_DISPLAY"):
            return WaylandInputBackend(), "wayland (ydotool/wtype)"
        if os.environ.get("DISPLAY"):
            return X11InputBackend(), "x11 (xdotool)"
        return SyntheticInputBackend(), "synthetic (no DISPLAY/WAYLAND_DISPLAY found)"
    raise BackendUnavailable(f"unknown input backend: {kind!r}")


# Post-action pacing (scaled 1/cursor_speed). Kept small: input backends
# are synchronous and the session's fresh-frame wait already gives apps a
# chance to react; long sleeps here stacked up per step in multi-step
# click/navigation flows. A "wait" with no readiness condition sleeps
# exactly its requested seconds; with conditions it polls in small chunks
# and returns as soon as they are met (seconds remains the cap).
_BASE_DELAY = {"move": 0.01, "click": 0.02, "double_click": 0.03,
               "right_click": 0.02, "drag": 0.05, "scroll": 0.015,
               "type": 0.01, "key": 0.015, "open_app": 0.05,
               "open_url": 0.05, "activate_window": 0.02, "wait": 0.0}

# Window readiness polling interval. Finer than the old 0.5 s so launches
# return a few hundred ms sooner without extending the overall timeout.
_WINDOW_POLL_INTERVAL_S = 0.1

_WAIT_CONDITION_POLL_INTERVAL = 0.05
_WAIT_CONDITION_KEYS = (
    "until_window_title", "until_window_gone",
    "until_file_exists", "until_file_gone", "until_file_min_bytes",
)


def _check_wait_conditions(backend, args) -> tuple[bool, str]:
    """Evaluate declarative wait readiness conditions.

    Returns ``(met, reason)``; all supplied conditions must be satisfied.
    Window checks use the backend's ``list_windows()`` (case-insensitive
    title substring, mirroring activate_window); file checks use
    ``os.path`` only.  Backend/filesystem errors count as "not met" so the
    wait still falls back to its seconds cap instead of failing the task.
    """
    met = True
    reasons = []
    if "until_window_title" in args or "until_window_gone" in args:
        lister = getattr(backend, "list_windows", None)
        titles = None
        if callable(lister):
            try:
                titles = []
                for win in lister() or []:
                    if isinstance(win, dict):
                        title = win.get("title", "")
                    else:
                        title = win
                    titles.append(str(title).lower())
            except Exception:
                titles = None
        if titles is None:
            met = False
            reasons.append("windows_unavailable")
        else:
            if "until_window_title" in args:
                needle = str(args["until_window_title"]).lower()
                found = any(needle in title for title in titles)
                if not found:
                    met = False
                reasons.append(
                    "window_title_found" if found else "window_title_missing")
            if "until_window_gone" in args:
                needle = str(args["until_window_gone"]).lower()
                gone = not any(needle in title for title in titles)
                if not gone:
                    met = False
                reasons.append("window_gone" if gone else "window_present")
    if "until_file_exists" in args:
        path = str(args["until_file_exists"])
        exists = False
        try:
            exists = os.path.exists(path)
            if exists and "until_file_min_bytes" in args:
                try:
                    exists = (os.path.getsize(path)
                              >= int(args["until_file_min_bytes"]))
                except Exception:
                    exists = False
        except Exception:
            exists = False
        if not exists:
            met = False
        reasons.append("file_exists" if exists else "file_missing")
    if "until_file_gone" in args:
        path = str(args["until_file_gone"])
        gone = False
        try:
            gone = not os.path.exists(path)
        except Exception:
            gone = False
        if not gone:
            met = False
        reasons.append("file_gone" if gone else "file_present")
    if not reasons:
        reasons.append("no_conditions")
    return met, ",".join(reasons)


class ActionPreempted(Exception):
    """Raised when a poll callback fires during pacing sleep: the
    backend action already happened, but the rest of the pacing
    delay is skipped so a queued steer can preempt (F3)."""


class ActionExecutor:
    """Executes safety-approved actions; cursor speed scales pacing (F8).

    `poll` (optional): zero-arg callable consulted between pacing
    sleep chunks; when it returns True, ActionPreempted is raised
    after the backend action, cutting the remaining delay short.
    Without poll, pacing is a single sleep (legacy behaviour)."""

    def __init__(self, backend, cursor_speed: float = 1.0, sleep=time.sleep,
                 poll=None):
        if not 0.1 <= cursor_speed <= 10.0:
            raise ValueError("cursor_speed must be within 0.1..10")
        self.backend, self.cursor_speed, self._sleep = backend, float(cursor_speed), sleep
        self._poll = poll

    def _pace(self, delay: float) -> None:
        if self._poll is None:
            self._sleep(delay)
            return
        remaining = delay
        while remaining > 0:
            chunk = min(0.01, remaining)
            self._sleep(chunk)
            remaining -= chunk
            if self._poll():
                raise ActionPreempted("pacing preempted by poll callback")

    def _release_backend(self) -> None:
        """Best-effort release of held backend input after an exception or
        preemption; backends without release hooks are left alone."""
        backend = self.backend
        released_any = False
        hooks_tried = []
        for name in ("release_all", "let_go"):
            fn = getattr(backend, name, None)
            if name == "let_go" and released_any:
                break
            if callable(fn):
                released_any = True
                hooks_tried.append(name)
                try:
                    fn()
                except Exception:
                    pass
        if _logging_active():
            _log_action_event(
                "release_input",
                {"backend": _backend_label(backend), "hooks": hooks_tried,
                 "released_any": released_any},
                component="input_backend")

    def execute(self, action: Action) -> float:
        b, a = self.backend, action.args
        kind = action.kind
        active = _logging_active()
        start = time.perf_counter() if active else 0.0
        planned_delay = _BASE_DELAY.get(kind, 0.02) / self.cursor_speed
        delay = None
        status = "ok"
        error_text = None
        preempted = False
        wait_extra = None
        if active:
            _log_action_event(
                "action_start",
                {"kind": kind, "args": dict(a) if isinstance(a, dict) else a,
                 "source": getattr(action, "source", ""),
                 "backend": _backend_label(b),
                 "cursor_speed": self.cursor_speed},
                component="action")
        try:
            if kind == "move": b.move(a["x"], a["y"])
            elif kind == "click": b.click(a.get("x", 0), a.get("y", 0))
            elif kind == "double_click": b.double_click(a.get("x", 0), a.get("y", 0))
            elif kind == "right_click": b.right_click(a.get("x", 0), a.get("y", 0))
            elif kind == "drag":
                b.drag(a.get("x1", a.get("x", 0)), a.get("y1", a.get("y", 0)), a["x"], a["y"])
            elif kind == "scroll": b.scroll(a.get("direction", "down"), int(a.get("amount", 3)))
            elif kind == "type": b.type_text(str(a.get("text", "")))
            elif kind == "key": b.press_key(tuple(a.get("keys", [])) or ("Return",))
            elif kind == "open_app": b.open_app(str(a.get("app", "")))
            elif kind == "open_url":
                url = validate_url(a.get("url"))
                opener = getattr(b, "open_url", None)
                if callable(opener):
                    opener(url)
                else:
                    _open_url(url)
            elif kind == "activate_window": b.activate_window(str(a.get("title", "")))
            elif kind == "send_message": b.send_message(str(a.get("text", "")))
            elif kind == "delete_file": b.delete_file(str(a.get("target", "")))
            elif kind == "wait":
                secs = float(a.get("seconds", 1.0) or 0.0)
                condition_keys = [k for k in _WAIT_CONDITION_KEYS if k in a]
                if condition_keys:
                    met, reason = _check_wait_conditions(b, a)
                    remaining = secs
                    waited = 0.0
                    while not met and remaining > 1e-9:
                        chunk = min(_WAIT_CONDITION_POLL_INTERVAL, remaining)
                        # Steer/stop preemption happens inside _pace's poll;
                        # normal condition polling does not consult poll.
                        self._pace(chunk)
                        remaining -= chunk
                        waited += chunk
                        met, reason = _check_wait_conditions(b, a)
                    wait_extra = {
                        "condition_met": bool(met),
                        "reason": reason,
                        "waited_s": round(waited, 6),
                        "cap_s": secs,
                        "conditions": {k: a.get(k) for k in condition_keys},
                    }
                elif secs > 0:
                    # Exact fixed sleep (legacy behavior), steer-preemptible
                    # via _pace's poll.
                    self._pace(secs)
                delay = 0.0
            elif kind in ("annotate", "overlay_text", "speak"):
                pass  # handled by session/overlay, no desktop input
            else:  # pragma: no cover - Action validates kinds
                raise ValueError(f"cannot execute kind {kind!r}")
            delay = _BASE_DELAY.get(kind, 0.02) / self.cursor_speed
            if delay > 0:
                self._pace(delay)
            return delay
        except ActionPreempted as exc:
            preempted = True
            status = "preempted"
            error_text = _error_text(exc)
            self._release_backend()
            raise
        except BaseException as exc:
            status = "error"
            error_text = _error_text(exc)
            self._release_backend()
            raise
        finally:
            if active:
                try:
                    delay_value = (delay if delay is not None
                                   else planned_delay)
                    data = {
                        "kind": kind,
                        "args": (dict(a) if isinstance(a, dict) else a),
                        "source": getattr(action, "source", ""),
                        "backend": _backend_label(b),
                        "status": status,
                        "duration_ms": (
                            time.perf_counter() - start) * 1000.0,
                        "delay_s": delay_value,
                        "delay": delay_value,
                        "planned_delay_s": planned_delay,
                        "preempted": preempted,
                        "error": error_text,
                    }
                    if wait_extra is not None:
                        data["wait_condition"] = wait_extra
                    _log_action_event(
                        "action_end", data, component="action",
                        level=(logging.WARNING if status == "error"
                               else logging.DEBUG))
                except Exception:
                    pass
