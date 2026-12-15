#!/usr/bin/env python3
"""Probe org.freedesktop.portal.ScreenCast via gdbus (no PyGObject needed).

Attempts CreateSession (and SelectSources if a session handle is
returned) against the session-bus portal frontend, printing each
step's result. Exit codes: 0 = session handle created, 2 = ScreenCast
interface absent (no backend), 1 = other failure/timeout.

Useful for diagnosing portal availability on a given compositor:
the frontend only exposes ScreenCast when a backend (portal-wlr,
portal-kde, ...) is installed, registered in portals.conf, and
successfully initialized.
"""
import re
import subprocess
import sys

DEST = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"


def extract_handle(text: str) -> str | None:
    m = re.search(r"/org/freedesktop/portal/desktop/request/[A-Za-z0-9_]+", text or "")
    return m.group(0) if m else None


def call(method: str, *args: str, timeout: int = 25) -> str:
    cmd = ["gdbus", "call", "--session", "--dest", DEST,
           "--object-path", PATH, "--method", f"{IFACE}.{method}", *args]
    print(f"CALL {method} {args}", flush=True)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"{method}: TIMEOUT after {timeout}s", flush=True)
        return ""
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    print(f"{method}: rc={r.returncode} out={out} err={err}", flush=True)
    return out + err


def main() -> int:
    out = call("CreateSession",
               "@a{sv} {'handle_token': <'openskydive_probe'>}")
    handle = extract_handle(out)
    print(f"handle: {handle}", flush=True)
    if handle:
        call("SelectSources", f"'{handle}'",
             "'@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
             "'cursor-mode': <uint32 2>}'")
        return 0
    if "UnknownMethod" in out or "No such interface" in out:
        print("result: ScreenCast interface absent (no backend registered)",
              flush=True)
        return 2
    print("result: no session handle (see output above)", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
