#!/usr/bin/env python3
"""Probe org.freedesktop.portal.ScreenCast via gdbus (no PyGObject needed).

Attempts CreateSession (and SelectSources if a session handle is
returned) against the session-bus portal frontend, printing each
step's result. If the frontend denies/absents the interface, falls
back to calling the wlr impl backend directly
(org.freedesktop.impl.portal.desktop.wlr), which bypasses frontend
permission checks such as Android's /proc/<pid>/root restrictions.

Exit codes: 0 = session created/started (+frame captured when --capture given),
2 = ScreenCast interface absent everywhere, 1 = other failure.
"""
import os
import re
import subprocess
import sys
from typing import NamedTuple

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


class StreamInfo(NamedTuple):
    node_id: int | None
    source_type: int | None


def extract_stream_info(text: str) -> StreamInfo:
    raw = text if isinstance(text, str) else ""
    m = re.search(r"streams': <\[\((?:uint32 )?(\d+),", raw)
    if not m:
        return StreamInfo(None, None)
    tail = raw[m.end():m.end() + 4096]
    source = re.search(r"'source_type'\s*:\s*<uint32\s+(\d+)>", tail)
    return StreamInfo(int(m.group(1)),
                      int(source.group(1)) if source else None)


def extract_stream_node(text: str) -> int | None:
    return extract_stream_info(text).node_id


def gst_capture_argv(node_id: int, out_path: str, timeout: int = 12) -> list[str]:
    return ["timeout", "-s", "INT", str(timeout), "gst-launch-1.0", "-q",
            "pipewiresrc", f"path={node_id}", "!", "videoconvert", "!", "pngenc",
            "!", "filesink", f"location={out_path}"]


def _capture_frame(start_output: str, out_path: str,
                   gst_plugin_path: str | None, timeout: int) -> bool:
    node = extract_stream_node(start_output)
    if node is None:
        print("capture: no stream node id in Start output", flush=True)
        return False
    env = dict(os.environ)
    if gst_plugin_path:
        env["GST_PLUGIN_PATH"] = (gst_plugin_path + os.pathsep +
                                  env.get("GST_PLUGIN_PATH", ""))
    argv = gst_capture_argv(node, out_path, timeout)
    print(f"capture: {' '.join(argv)}", flush=True)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=env,
                           timeout=timeout + 15)
    except subprocess.TimeoutExpired:
        print("capture: gst-launch timed out", flush=True)
        return False
    ok = False
    try:
        with open(out_path, "rb") as fh:
            ok = fh.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        ok = False
    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    err = (r.stderr or "").strip()[:200]
    print(f"capture: rc={r.returncode} png_ok={ok} size={size} err={err}", flush=True)
    return ok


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
    capture_path = None
    gst_plugin_path = None
    capture_timeout = 12
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--capture" and i + 1 < len(argv):
            capture_path = argv[i + 1]
            i += 2
            continue
        if a == "--gst-plugin-path" and i + 1 < len(argv):
            gst_plugin_path = argv[i + 1]
            i += 2
            continue
        if a == "--capture-timeout" and i + 1 < len(argv):
            capture_timeout = int(argv[i + 1])
            i += 2
            continue
        i += 1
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
            print(f"impl session started (frontend bypassed) -> {out3}", flush=True)
            if capture_path:
                return 0 if _capture_frame(out3, capture_path,
                                           gst_plugin_path,
                                           capture_timeout) else 1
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
