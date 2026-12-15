#!/usr/bin/env python3
"""Probe org.freedesktop.portal.ScreenCast via gdbus (no PyGObject needed).

Attempts CreateSession (and SelectSources if a session handle is
returned) against the session-bus portal frontend, printing each
step's result. If the frontend denies/absents the interface, falls
back to calling the wlr impl backend directly
(org.freedesktop.impl.portal.desktop.wlr), which bypasses frontend
permission checks such as Android's /proc/<pid>/root restrictions.

Exit codes: 0 = session created (+sources/start via impl when available),
2 = ScreenCast interface absent everywhere, 1 = other failure.
"""
import re
import subprocess
import sys

DEST = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"
IMPL_DEST = "org.freedesktop.impl.portal.desktop.wlr"
IMPL_PATH = "/org/freedesktop/portal/desktop"
IMPL_IFACE = "org.freedesktop.impl.portal.ScreenCast"

_SELECT_OPTS = ("@a{sv} {'types': <uint32 3>, 'multiple': <false>, "
                "'cursor-mode': <uint32 2>}")


def extract_handle(text: str) -> str | None:
    m = re.search(r"/org/freedesktop/portal/desktop/request/[A-Za-z0-9_]+", text or "")
    return m.group(0) if m else None


def parse_response_code(text: str) -> int | None:
    m = re.search(r"uint32 (\d+)", text or "")
    return int(m.group(1)) if m else None


def call(method: str, *args: str, dest: str = DEST, path: str = PATH,
         iface: str = IFACE, timeout: int = 25) -> tuple[str, int]:
    cmd = ["gdbus", "call", "--session", "--dest", dest,
           "--object-path", path, "--method", f"{iface}.{method}", *args]
    print(f"CALL {dest} {method} {args}", flush=True)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"{method}: TIMEOUT after {timeout}s", flush=True)
        return "", 124
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    print(f"{method}: rc={r.returncode} out={out} err={err}", flush=True)
    return out + err, r.returncode


def main() -> int:
    out, _rc = call("CreateSession",
                    "@a{sv} {'handle_token': <'openskydive_probe'>}")
    handle = extract_handle(out)
    print(f"handle: {handle}", flush=True)
    if handle:
        call("SelectSources", handle, _SELECT_OPTS)
        return 0

    print("trying direct impl backend...", flush=True)
    # Impl API (portal-wlr): CreateSession(request_handle o,
    # session_handle o, app_id s, options a{sv}) -> (u response, a{sv} results)
    request_handle = "/org/freedesktop/portal/desktop/request/openskydive_probe"
    session_handle = "/org/freedesktop/portal/desktop/request/openskydive_session1"
    out2, rc2 = call("CreateSession", request_handle, session_handle,
                     "openskydive", "@a{sv} {}",
                     dest=IMPL_DEST, path=IMPL_PATH, iface=IMPL_IFACE)
    if rc2 == 0:
        print(f"impl session created: request={request_handle} "
              f"session={session_handle} -> {out2}", flush=True)
        sel_out, sel_rc = call("SelectSources", request_handle, session_handle,
                               "openskydive", _SELECT_OPTS,
                               dest=IMPL_DEST, path=IMPL_PATH, iface=IMPL_IFACE)
        if sel_rc != 0 or parse_response_code(sel_out) != 0:
            print("result: impl SelectSources did not succeed (see above)",
                  flush=True)
            return 1
        start_request = "/org/freedesktop/portal/desktop/request/openskydive_start"
        out3, rc3 = call("Start", start_request, session_handle,
                         "openskydive", "", "@a{sv} {}",
                         dest=IMPL_DEST, path=IMPL_PATH, iface=IMPL_IFACE)
        if rc3 == 0 and parse_response_code(out3) == 0:
            print(f"result: impl session started (frontend bypassed) "
                  f"-> {out3}", flush=True)
            return 0
        print("result: impl Start did not succeed (see above)", flush=True)
        return 1

    combined = out + out2
    if "UnknownMethod" in combined or "No such interface" in combined:
        print("result: ScreenCast interface absent (no backend registered)",
              flush=True)
        return 2
    print("result: no session handle (see output above)", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
