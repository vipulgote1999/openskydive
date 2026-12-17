"""Per-app notes: short instructions the user wants followed in one app only.

Ported from Freefall's ``app_notes.py`` (MIT).  Notes are the user's own
words, kept in one owner-only JSON file in the state/data folder
(``~/.local/state/openskydive/app-notes.json`` or
``OPENSKYDIVE_APP_NOTES_FILE``), capped so they cannot crowd the prompt, and
never change safety rules (the safety guard never reads them).
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback below
    fcntl = None
try:
    import msvcrt
except ImportError:  # macOS and Linux
    msvcrt = None

LOCK_WAIT_S = 10.0
SHARING_RETRY_S = (0.001, 0.004, 0.016, 0.032, 0.064)
FILE_NAME = "app-notes.json"
MAX_APPS = 10
MAX_LINES = 5
MAX_CHARS = 200
MAX_APP_NAME = 256


class AppNotesError(ValueError):
    """A note or app name the store refuses, or a file it will not overwrite."""


def app_key(name: str) -> str:
    """Compare app names ignoring case, spaces and a trailing .app/.exe."""
    key = str(name or "").strip().lower()
    for suffix in (".app", ".exe"):
        key = key.removesuffix(suffix)
    return key.strip()


def _lock_windows(fd: int) -> None:  # pragma: no cover
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise AppNotesError(
                    "another program kept the per-app notes locked; try again")
            time.sleep(0.01)


def _while_shared(op):  # pragma: no cover - Windows retry helper
    for delay in SHARING_RETRY_S:
        try:
            return op()
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    return op()


def _check_app(name: str) -> str:
    if not isinstance(name, str) or not app_key(name):
        raise AppNotesError("app name is empty")
    name = name.strip()
    if len(name) > MAX_APP_NAME or not name.isprintable():
        raise AppNotesError(
            f"app name must be printable and at most {MAX_APP_NAME} characters")
    return name


def _check_line(line: str) -> str:
    if not isinstance(line, str) or not line.strip():
        raise AppNotesError("note is empty")
    line = line.strip()
    if not line.isprintable():
        raise AppNotesError("a note is one line of plain text")
    if len(line) > MAX_CHARS:
        raise AppNotesError(f"a note is at most {MAX_CHARS} characters")
    return line


def default_notes_path(env=None) -> Path:
    env = os.environ if env is None else env
    raw = str(env.get("OPENSKYDIVE_APP_NOTES_FILE", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = str(env.get("XDG_STATE_HOME", "") or "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "state"
    return root / "openskydive" / FILE_NAME


class AppNotes:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    @classmethod
    def in_data_dir(cls, data_dir: str | Path) -> "AppNotes":
        return cls(Path(data_dir).expanduser() / FILE_NAME)

    # -- read ------------------------------------------------------------
    def _read(self) -> dict[str, list[str]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise AppNotesError(f"cannot read {self.path}: {exc}") from exc
        apps = raw.get("apps") if isinstance(raw, dict) else None
        if not isinstance(apps, dict):
            raise AppNotesError(f"cannot read {self.path}: no apps table")
        version = raw.get("version", 1)
        if type(version) is not int or version != 1:
            raise AppNotesError(
                f"cannot read {self.path}: unsupported app-notes version")
        out: dict[str, list[str]] = {}
        for name, lines in apps.items():
            if len(out) >= MAX_APPS or not isinstance(lines, list):
                continue
            try:
                name = _check_app(name)
            except AppNotesError:
                continue
            kept = []
            for line in lines:
                try:
                    kept.append(_check_line(line))
                except AppNotesError:
                    continue
            if kept:
                out[name] = kept[:MAX_LINES]
        return out

    def all(self) -> dict[str, list[str]]:
        return self._read()

    def for_app(self, name: str | None) -> tuple[str, list[str]] | None:
        if not name or not app_key(name):
            return None
        try:
            notes = self._read()
        except AppNotesError:
            return None
        key = app_key(name)
        for app, lines in notes.items():
            if app_key(app) == key:
                return app, lines
        return None

    def for_terms(self, terms) -> tuple[str, list[str]] | None:
        """Best note match for active-window title/class terms.

        Exact normalized match first; then a unique substring match on
        word-ish boundaries (so "Gmail" matches a Chrome title ending
        "- Gmail - Google Chrome" without matching "Mailspring").
        """
        cleaned = []
        for term in terms or ():
            t = str(term or "").strip()
            if t:
                cleaned.append(t)
        if not cleaned:
            return None
        try:
            notes = self._read()
        except AppNotesError:
            return None
        keys = [(app_key(app), app, lines) for app, lines in notes.items()]
        # exact match
        for term in cleaned:
            tk = app_key(term)
            for k, app, lines in keys:
                if tk == k:
                    return app, lines
        # title segment / substring match (word boundary)
        import re
        sub = []
        for k, app, lines in keys:
            if not k:
                continue
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])",
                             re.I)
            if any(pat.search(t) for t in cleaned):
                sub.append((k, app, lines))
        if len(sub) == 1:
            return sub[0][1], sub[0][2]
        return None

    def prompt_block(self, terms) -> str | None:
        hit = self.for_terms(terms)
        if not hit:
            return None
        app, lines = hit
        body = "\n".join(f"- {line}" for line in lines)
        return (
            f"App notes for active app ({app}) — user's own instructions for "
            f"this app only; follow them but safety rules still apply:\n{body}")

    # -- write -----------------------------------------------------------
    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path.with_name(self.path.name + ".lock"),
                     os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            elif msvcrt is not None:  # pragma: no cover
                _lock_windows(fd)
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                yield
        finally:
            os.close(fd)

    def _write(self, notes: dict[str, list[str]]) -> None:
        if not notes:
            self._unlink()
            return
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "apps": notes}, fh,
                          ensure_ascii=False, indent=2)
            _while_shared(lambda: os.replace(tmp, self.path))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _unlink(self) -> None:
        try:
            _while_shared(self.path.unlink)
        except FileNotFoundError:
            pass

    def add(self, app: str, line: str) -> tuple[str, list[str]]:
        app, line = _check_app(app), _check_line(line)
        with self._locked():
            notes = self._read()
            stored = next((a for a in notes if app_key(a) == app_key(app)), None)
            if stored is None:
                if len(notes) >= MAX_APPS:
                    raise AppNotesError(
                        f"notes are kept for at most {MAX_APPS} apps; remove one first")
                stored, notes[app] = app, []
            if line in notes[stored]:
                raise AppNotesError(f"{stored} already has that note")
            if len(notes[stored]) >= MAX_LINES:
                raise AppNotesError(
                    f"{stored} already has {MAX_LINES} notes; remove some first")
            notes[stored].append(line)
            self._write(notes)
        return stored, notes[stored]

    def remove(self, app: str) -> str | None:
        if not app_key(app):
            return None
        with self._locked():
            notes = self._read()
            stored = next((a for a in notes if app_key(a) == app_key(app)), None)
            if stored is None:
                return None
            del notes[stored]
            self._write(notes)
        return stored

    def clear(self) -> None:
        with self._locked():
            self._unlink()
