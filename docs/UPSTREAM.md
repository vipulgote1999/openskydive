# Prior-art evaluation: saadkamal/opensky

Supplied by the project owner during development:
<https://github.com/saadkamal/opensky>

## What it is (observed)

- `saadkamal/opensky` v0.7.0 — “An experimental open-source alternative to
  OpenAI Skydive for macOS, Windows and Linux. Control your desktop by
  voice or text.”
- Licence: **MIT** (`LICENSE`, SPDX MIT via GitHub API).
- Stack: JavaScript/Electron (`package.json`: `start`, `test`
  (`node --test`), `dist:linux` via electron-builder producing an x64
  AppImage + tar.gz). ~97 MB working tree, ~590 KB JS.
- Linux (`app/linux.js`, `docs/linux.md`): X11 input via `xdotool`;
  Hyprland/Wayland via compositor tooling; Omarchy guide.
- Security pattern worth copying: input is *deliberately unprivileged*,
  processes are spawned argv-only (never shell-interpolated prompts),
  typed text is passed on **stdin**, coordinates are validated as
  integers, and Wayland compositors never fall through to X11 input.

## Local verification (observed, this machine)

```
$ node --test test/linux.test.js test/linux-controls.test.js \
             test/input-guard.test.js test/control-guard.test.js
ℹ tests 28  pass 28  fail 0
```

(Node v26.3.1, no `npm install` needed for those suites.)

## Decision (documented, no question asked)

OpenSkydive does **not** vendor or fork the Electron tree because:

1. This project's contract is a clean-room, build-from-source Linux app
   that builds and tests from a clean clone anywhere — including ARM /
   Termux / headless CI — with only Python's standard library.
2. The Electron tree needs x64 packaging to *ship* (`dist:linux` builds
   an x64 AppImage); it cannot be built or run as a packaged app on this
   ARM host, so vendoring it would break the clean-clone verification.
3. No code is copied. The proven *patterns* above (argv-only execution,
   stdin typing, integer-coordinate validation, no X11 fallthrough on
   Wayland, per-compositor key mapping) are adopted in OpenSkydive's own
   `input_backends.py`, written independently.

Credit: `saadkamal/opensky` (MIT) is prior art and, today, the most
complete GUI alternative. If you want that Electron application, build
it from its own repository; OpenSkydive is the dependency-free Linux
engine alternative (headless-friendly, mock/local providers, strict
no-retention defaults).
