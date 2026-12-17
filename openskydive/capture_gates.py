"""Capture gating: frame-hold generations, app exclusions, display selection.

Ports Freefall capture-safety rules:
- ``FrameHoldGate`` (PR #1183): a held capture refuses commands/frames until
  released; releasing increments a generation so a pre-hold frame or a
  command dispatched before the hold can never become valid merely because
  the hold flag cleared later.
- ``validate_exclusions`` (PR #1623): backends that cannot hide excluded
  windows must refuse ``--exclude-app`` instead of silently capturing them.
- ``validate_display_selection`` (PR #1563/#576/#275): refuse a display
  index that does not exist, and fail closed when only the primary display
  is captured rather than silently capturing the wrong screen.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess


class CaptureGateError(ValueError):
    """A capture request that must be refused rather than weakened."""


class FrameHoldGate:
    """Generation-tracked frame-hold gate (pure, thread-safe by contract)."""

    def __init__(self) -> None:
        self._held = False
        self._generation = 1
        self._held_generation: int | None = None
        self.held_count = 0
        self.refused = 0

    @property
    def held(self) -> bool:
        return self._held

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def hold_generation(self) -> int | None:
        return self._held_generation

    def hold(self) -> int:
        """Enter a hold; repeated holds keep the same generation."""
        if not self._held:
            self._held = True
            self._held_generation = self._generation
            self.held_count += 1
        return self._generation

    def release(self) -> int:
        """Clear a hold and bump the generation so old frames/commands stay stale."""
        if self._held:
            self._held = False
            self._held_generation = None
            self._generation += 1
        return self._generation

    def frame(self, frame_generation: int | None = None):
        """Accept a frame only when not held and generation matches.

        Returns ``(accepted, generation)``; refused frames never become
        valid later because the caller must use the returned generation.
        """
        if self._held:
            self.refused += 1
            return False, self._generation
        if frame_generation is not None and frame_generation != self._generation:
            self.refused += 1
            return False, self._generation
        return True, self._generation

    def dispatch_token(self) -> int:
        """Record before waiting for recovery/animation or any await."""
        return self._generation

    def dispatch_allowed(self, token: int) -> bool:
        """Refuse if held now or if a hold/release cycle happened since token."""
        if self._held or int(token) != self._generation:
            self.refused += 1
            return False
        return True


_SUPPORTED_EXCLUSION_BACKENDS: frozenset[str] = frozenset()


def backend_supports_exclusions(backend: str) -> bool:
    return str(backend or "").strip().lower() in _SUPPORTED_EXCLUSION_BACKENDS


def normalize_exclude_apps(apps) -> list[str]:
    out: list[str] = []
    for raw in apps or ():
        name = str(raw or "").strip()
        if not name:
            raise CaptureGateError("--exclude-app needs a non-empty app name")
        if len(name) > 120 or not name.isprintable():
            raise CaptureGateError("--exclude-app name must be printable and <=120 chars")
        if name not in out:
            out.append(name)
    return out


def validate_exclusions(backend: str, apps) -> list[str]:
    """Fail closed when a backend cannot actually hide excluded apps.

    Returns the normalized exclusion list (empty when none requested).
    """
    names = normalize_exclude_apps(apps)
    if names and not backend_supports_exclusions(backend):
        raise CaptureGateError(
            f"--exclude-app ({', '.join(names)}) is not supported by the "
            f"{backend or 'selected'} capture backend; refusing rather than "
            "silently capturing excluded apps")
    return names


def _available_display_count(env=None) -> int:
    env = os.environ if env is None else env
    if not env.get("DISPLAY"):
        return 1
    try:
        if shutil.which("xrandr"):
            r = subprocess.run(
                ["xrandr", "--listmonitors"], capture_output=True, text=True,
                timeout=3, stdin=subprocess.DEVNULL, env=dict(env))
            if r.returncode == 0:
                monitors = [ln for ln in r.stdout.splitlines()
                            if re.match(r"^\s*\d+:", ln)]
                if monitors:
                    return len(monitors)
        if shutil.which("xdpyinfo"):
            r = subprocess.run(
                ["xdpyinfo"], capture_output=True, text=True, timeout=3,
                stdin=subprocess.DEVNULL, env=dict(env))
            if r.returncode == 0:
                m = re.search(r"number of screens:\s*(\d+)", r.stdout)
                if m:
                    return max(1, int(m.group(1)))
    except Exception:
        pass
    return 1


def validate_display_selection(index: int | None, backend: str, *,
                               env=None) -> int:
    """Validate a requested display/monitor index; only primary (0) supported."""
    if index is None:
        return 0
    if isinstance(index, bool) or not isinstance(index, int):
        raise CaptureGateError("--display must be an integer monitor index")
    if index < 0:
        raise CaptureGateError("--display must be >= 0")
    if index == 0:
        return 0
    count = _available_display_count(env)
    if index >= count:
        raise CaptureGateError(
            f"--display {index} does not exist (available display indexes: "
            f"0{'..'+str(count-1) if count > 1 else ''})")
    raise CaptureGateError(
        f"--display {index}: only primary display 0 capture is supported by "
        "this backend; refusing to silently capture the wrong display")
