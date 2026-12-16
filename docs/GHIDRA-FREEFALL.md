# Ghidra Reverse Engineering: Freefall Linux Client v0.2.0

## 1. Scope and Artifact Provenance

| Item | Value |
|---|---|
| Artifact | Freefall v0.2.0 Linux AppImage (native client) |
| Artifact provenance | Downloaded from the GitHub release and extracted during task setup (via proxy parallel chunks, SHA256 `30abdde7684ad2dcf37246ee19b5af6e9bb0eaac45c811659ca765f7b67322f0` verified against the GitHub release digest), then imported into Ghidra for analysis; no new downloads or re-imports were performed during Ghidra analysis |
| Extracted binary | `/tmp/opencode/freefall-appimage/squashfs-root/usr/bin/freefall-linux` |
| File type | ELF 64-bit LSB PIE, x86-64, dynamically linked, **stripped** |
| Source clone for correlation | `/tmp/opencode/freefall-analysis`, commit `2c67a77` (`Freefall 0.2.0: security hardening ...`) |
| Ghidra program | `/freefall-linux` (already open; program name `freefall-linux`) |
| Ghidra server | Existing MCP project `GhidraMcpTest`, headless server PID 132810 on `127.0.0.1:8089`; not restarted, no new import or downloads during analysis |
| Ghidra metadata | `x86:LE:64:default`, little endian, compiler `gcc`, base `0x00100000`, 33 memory blocks, 3,333,932 bytes of memory, 2,812 functions, 27,013 symbols |
| Key segments (Ghidra addresses) | `.rodata` `0x00111bc0`–`0x00141ce7`; `.text` `0x00195900`–`0x004209ed`; `.data.rel.ro` `0x00421ac0`–`0x0042cf1f` |
| Address translation | Ghidra base is ELF VMA + `0x00100000` (for `.rodata`, Ghidra address = file offset + `0x00100000`) |

The artifact was downloaded/extracted and imported into Ghidra during task setup; during the Ghidra analysis itself, no new downloads or re-imports were performed. No runtime execution or dynamic instrumentation was performed, and no repository edits were made other than creating `docs/GHIDRA-FREEFALL.md`.

## 2. Tooling and Methodology

All binary analysis used the already-connected Ghidra MCP tools inside Code Mode (`tools["ghidra-mcp"].*`). Calls were serialized and bounded; no JVM heap/thread settings were changed; no program mutations or saves were issued.

Tools used:
- Discovery/context: `list_open_programs`, `get_metadata`, `get_function_count`, `list_program_items` (`segments`, `imports`), `list_strings`, `search_strings`.
- Memory/strings: `inspect_memory_content` (chunked reads; tool capped returned bytes around 2,976 per call), `search_instructions`.
- Cross-references: `get_xrefs_to` (including multi-address form).
- Functions: `get_functions` with `function=` and `fields` (`decompiled_code`, `entry_point`, `body_start`, `body_end`, `signature`, `callers`, `callees`), plus `disassemble_bytes` for instruction-level context and cases where decompilation was not available.
- `search_instructions` was used with `operand_pattern` on the whole program (reported 538,694–538,771 analyzed instructions per scan).
- Source correlation used read-only `grep`/`nl`/`sed` in `/tmp/opencode/freefall-analysis`.

Important tooling observations:
- `search_strings`/`list_strings` return Ghidra-defined strings, not every ASCII byte in merged `.rodata` blobs. Many Rust literals are adjacent with no NUL separators, and some short literals are emitted as immediate instruction constants rather than `.rodata` strings. I therefore located exact literal starts in Ghidra memory with `inspect_memory_content` and confirmed code references with `get_xrefs_to`/`search_instructions`/`disassemble_bytes`.
- `get_functions` returned decompiled code for the eight functions profiled below (706–2,608 decompiled lines each). Signature strings such as `undefined FUN_xxxx(void)` are Ghidra's stripped-binary placeholder types and are not treated as real prototypes.
- `FUN_002c5bb0` decompilation failed with Ghidra error: `Low-level Error: Bad instruction count exceeded: ... Instruction at (ram,0x002dcafa) overlaps instruction at (ram,0x002dcaf9)`. That function was analyzed with `disassemble_bytes`, string xrefs, and its caller list instead.
- All addresses below are Ghidra addresses unless explicitly labeled file offset.

## 3. Key Findings Table

| # | Ghidra function / entry | Body | Inferred role (source correlation) | Primary binary evidence | Ghidra analysis status |
|---|---|---|---|---|---|
| 1 | `FUN_002bd500` / `0x002bd500` | `0x002bd500`–`0x002bfb04` | `freefall_linux::main` with inlined `runner::parse_args`, CLI error paths, and disclosure path | USAGE string `0x0012816c` ref at `0x002bf7e6`; default brain URL `0x0012814e` ref at `0x002bd819`; mode error `0x001281ee` at `0x002bf874`; drive refusal `0x00128219` at `0x002beb14`; calls `FUN_00216460` and `FUN_002c03f0` | Decompiled, 1,545 lines |
| 2 | `FUN_001c2ef0` / `0x001c2ef0` | `0x001c2ef0`–`0x001c720c` | `WsTransport::connect` with inlined `loopback_addr` (ws:// loopback validation + tungstenite client handshake) | Strings `"only ws:// to a local brain is supported"` `0x00128291` (`0x001c2f48`), `"bad brain address"` `0x001282c4` (`0x001c3a86`), `"the brain must be on this machine (loopback)"` `0x001282d5` (`0x001c3ad9`), `"no credentials in the brain URL"` `0x00128301` (`0x001c365e`) | Decompiled, 2,608 lines |
| 3 | `FUN_002c03f0` / `0x002c03f0` | `0x002c03f0`–`0x002c2d48` | `runner::run_with_output` (with inlined `Client::start`/`send_text` path; calls `WsTransport::connect` and `Client::pump`) | Calls `FUN_001c2ef0` at decompile line 492 and `FUN_002c5bb0` at line 1334; `"no session.created from the brain"` `0x0012dc21` at `0x002c1f08`; `"input.text.append"` `0x0012dc5a` at `0x002c22e9` | Decompiled, 1,741 lines |
| 4 | `FUN_00216460` / `0x00216460` | `0x00216460`–`0x00219433` | `freefall_linux::linux::build` with inlined X11 extension checks and XInput2 monitor startup | `"no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)"` decompile line 664; `"Private mode needs the X Composite and Damage extensions, which this X server lacks"` line 1413 and `0x0012da94` ref `0x00218c7f`; `"the X server lacks XInput 2"` at `0x00218851`; `"freefall-xi2-monitor"` ref `0x00218faf`; calls `FUN_00220ca0` line 761 and `FUN_00228130` line 847 | Decompiled, 1,991 lines |
| 5 | `FUN_00220ca0` / `0x00220ca0` | `0x00220ca0`–`0x00224501` | `portal_dbus::Portal::start` (ScreenCast/RemoteDesktop portal session + OpenPipeWireRemote) | `"SelectSources"` in decompile lines 324/441 calls to `FUN_0027e390`; `"OpenPipeWireRemote"` line 1818; `"Private mode needs a window, and a whole screen was picked"` `0x0012d865` at `0x00223c4e`; adjacent compare against `0x2` (SOURCE_WINDOW) at `0x00223c14` | Decompiled, 2,420 lines |
| 6 | `FUN_00228130` / `0x00228130` | `0x00228130`–`0x0022aebc` | `portal_dbus::start_shortcut_monitor` (GlobalShortcuts portal bind + Activated signal thread) | `"freefall-stop"` `0x0012d6bc` at `0x002284b4`/`0x002284bb`; `"Stop Freefall (everything it is doing)"` `0x0012dc91`; `"freefall-stop-shortcut"` `0x0012dcfd` at `0x0022ac52`; decompile line 1735 call with `"Activated"`; line 615 `"ResponseHTTP/1.0"` | Decompiled, 1,868 lines |
| 7 | `FUN_001eaf60` / `0x001eaf60` | `0x001eaf60`–`0x001ec223` | `pw::PipeWireFrames::start` (PipeWire capture thread and stream setup) | `"freefall-capture"` `0x00112830` ref `0x001eb1af`; decompile calls `pw_stream_new` line 252, `pw_stream_connect` line 578, `pw_context_connect_fd` line 188, `pw_main_loop_run` line 601, `pw_stream_destroy` line 609; properties `"Capture"` line 237 and `"Screen"` line 241 | Decompiled, 706 lines |
| 8 | `FUN_002cb810` / `0x002cb810` | `0x002cb810`–`0x002cc876` | `Client::capture_once` with inlined privacy `FrameGuard` owner/process checks | `"frame not from the bound target"` `0x001280d4` at `0x002cbd68` (length 0x1f); `"target exited or its pid was reused"` `0x001280b1` at `0x002cbed7` (length 0x23); guard compares owner option tag/pid/start-time and calls process-probe vtable, then latches reason | Decompiled, 736 lines |

## 4. Function Profiles and Source Correlation

### 4.1 `FUN_002bd500` — CLI entry / argument parsing / disclosure

- **Call graph:** Ghidra shows no callers (entry path not named by symbols); called functions include `FUN_00216460` (Linux backend build) at decompile line 915, `FUN_002c03f0` (`run_with_output`) at lines 1038 and 1498, plus `FUN_002c0060` and `FUN_002c02a0`.
- **Decompiler observations:** The function contains argument-vector iteration and error construction with repeated small string copies (`builtin_strncpy`/MOVDQU), e.g. line 475 `builtin_strncpy(..., ":8765/v1", 8)`, line 476 `... "/session"`, lines 477–478 immediate qword stores `0x3732312f2f3a7377` / `0x383a312e302e302e` reconstructing the default loopback URL bytes. It constructs the `usage: --fake ...` message from string chunks, tests mode strings against `dry-run`/`background`/`guide`/`drive`, and calls the Linux backend builder before dispatch to `run_with_output`.
- **Verified string references (via `get_xrefs_to`):**
  - `0x0012816c` `"usage: --fake [--brain URL] [--text TEXT] [--mode dry-run|background|guide] [--private NAME] [--seconds N]"` from `0x002bf7e6` (`MOVDQU XMM0, [0x0012816c]`, followed by copies into heap error string; Ghidra decompile shows the chunks around lines 475–507).
  - `0x0012814e` `"ws://127.0.0.1:8765/v1/session"` from `0x002bd819`.
  - `0x001281ee` `"mode is dry-run, background, guide or drive"` from `0x002bf874`.
  - `0x00128219` `"drive mode needs the app's consent flow, which this headless client does not have"` from `0x002beb14`.
  - `0x001281d6` `"seconds must be a number"` from `0x002be501`.
  - `0x0012d712` `"your full screen (display 1)"` referenced from `0x002be889` (disclosure path).
- **Source correlation:** `clients/core/src/runner.rs:32-70` (`parse_args`), `:72-73` (`USAGE`); `clients/linux/src/lib.rs:63-73` (`disclosure`), `:115` (`main`). The binary's usage string matches source exactly. Only `--brain`, `--text`, `--mode`, `--private`, `--seconds`, `--fake`, `--help`/`-h` are in this parser; no `--backend`, standalone `--dry-run`, or standalone `--guide` flag is present in the native Linux client (those are brain-CLI concepts in the source tree, not this binary).
- **Behavioral observations:** Drive mode is rejected during argument parsing before backend startup; unknown flags and missing flag values return usage/error and exit path (`main` returns 2 on parse error in source `lib.rs:115-134`). `--help`/`-h` returns `USAGE` as an error string rather than a normal successful help action.

### 4.2 `FUN_001c2ef0` — `WsTransport::connect` / loopback policy

- **Call graph:** Sole caller `FUN_002c03f0` (`run_with_output`); decompiled body invokes `FUN_001bc1b0`, `FUN_001bfc90`, and `FUN_002da960` along the URL/address-resolution path.
- **Decompiler observations:** 2,608 decompiled lines because the function includes inlined URL parsing, `ToSocketAddrs`, error-string construction, `TcpStream::connect_timeout`, and the giant tungstenite handshake client. At entry disassembly `0x001c2f04` checks length >= 5 and `0x001c2f0a`–`0x001c2f1a` compares the 5-byte `"ws://"` prefix using immediate XOR constants (`0x2f3a7377`, byte `0x2f`); failure path builds the error string at `0x001c2f48`.
- **Verified string references:**
  - `0x00128291` `"only ws:// to a local brain is supported"` at `0x001c2f48`.
  - `0x001282c4` `"bad brain address"` at `0x001c3a86`.
  - `0x001282d5` `"the brain must be on this machine (loopback)"` at `0x001c3ad9`.
  - `0x00128301` `"no credentials in the brain URL"` at `0x001c365e`.
  - `0x0011f782` `"brain URL must end in "` exists in `.rodata` (format-string style; no direct code xref found by `get_xrefs_to`, likely referenced via format arguments/static tables).
- **Source correlation:** `clients/core/src/transport.rs:31-54` (`loopback_addr`) and `:61-68` (`WsTransport::connect`). The source enforces `ws://` prefix, path `/v1/session`, no `@` userinfo, and all resolved addresses loopback; `wss://` is rejected by the `strip_prefix("ws://")` rule. Binary strings and branch structure match this policy.

### 4.3 `FUN_002c03f0` — `run_with_output` / session lifecycle start

- **Call graph:** Only caller `FUN_002bd500`; notable callees include `FUN_001c2ef0` (`WsTransport::connect`) during decompile line 492 and `FUN_002c5bb0` (`Client::pump`) at line 1334. It also calls `FUN_001c86f0` around line 633 (mode/scope setup path).
- **Decompiler observations:** The function sets up `ClientConfig` / private capture scope, connects the WebSocket, constructs the client, calls the session create/start loop, emits the session line, sends a capture, and sends text when present; this matches LLVM inlining of parts of `Client::start` and `send_text` into `run_with_output`. Decompile has 1,741 lines.
- **Verified string references:**
  - `0x0012dc21` `"no session.created from the brain"` at `0x002c1f08` (loads 0x21-byte error string using `MOVUPS` from `0x0012dc21` plus terminator handling).
  - `0x0012dc5a` `"input.text.append"` at `0x002c22e9` (constructs event kind string; adjacent packet/envelope serialization path).
- **Source correlation:** `clients/core/src/runner.rs:157-223` (`run_with_output`: config/private scope, `WsTransport::connect(&a.brain, 5s)`, `Client::start(5s)`, `capture_once`, `send_text`, `wait_for_task`, output and release), and `clients/core/src/session.rs:135-178` (`start`: modes/capabilities/target_app/drive_consent/platform, `session.create`, wait for `session.created`, else error `no session.created from the brain`). Source also shows display selection for Windows only; on Linux private scope uses display 1 in this path.

### 4.4 `FUN_00216460` — Linux backend construction (`linux::build`)

- **Call graph:** Sole caller `FUN_002bd500`; calls `FUN_00220ca0` (`Portal::start`) at decompile line 761 and `FUN_00228130` (`start_shortcut_monitor`) at line 847. Contains additional inlined X11 extension checks and XInput2 monitor setup.
- **Decompiler observations:** 1,991 lines. Detects display server from environment (uses `"WAYLAND_DISPLAY"` at line 276, `"DISPLAY"` and error at line 664), branches into X11 vs Wayland portal setup, creates the Private-mode AT-SPI connection when `--private` is supplied, and for acting modes uses XTest or portal RemoteDesktop input. The AT-SPI gate error string is present at `0x0011c18c`, but no direct code xref was recovered (`get_xrefs_to` empty and `search_instructions` operand scan empty); likely reached through format-args/static metadata or an unanalyzed reference path.
- **Verified string references / code locations:**
  - `0x0012da94` `"Private mode needs the X Composite and Damage extensions, which this X server lacks"` at `0x00218c7f` (`MOVDQU` into heap string, length 0x53).
  - `0x0012dd27` `"the X server lacks XInput 2"` at `0x00218851` (length 0x1b).
  - `0x0012dd13` `"freefall-xi2-monitor"` at `0x00218faf` (length 0x14; thread name construction before XInput raw-event setup).
  - Decompile line 664 literal `"no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)"`; line 1413 literal `"Private mode needs the X Composite and Damage extensions, which this X server lacks"`.
  - `0x0011c18c` `"Private mode needs the AT-SPI bus (at-spi2-core): "` observed in `.rodata`.
- **Source correlation:** `clients/linux/src/lib.rs:174-245` (`linux::build`: display detection, Private-mode-only AT-SPI connection, X11/Portal selection, input backends, monitors), `clients/linux/src/display.rs:13-23` (`detect`), `clients/linux/src/x11.rs:330-343` (Composite/Damage version checks and Private-mode refusal), `:726-768` (`start_monitor` XInput 2.0 check, `"freefall-xi2-monitor"` thread). Binary strings/refs match the source.

### 4.5 `FUN_00220ca0` — `portal_dbus::Portal::start`

- **Call graph:** Sole caller `FUN_00216460`. Decompiled calls are dominated by zbus generated proxy/request machinery (`FUN_0027e390` for repeated `SelectSources` requests at lines 324/441; `FUN_00282f70` for `OpenPipeWireRemote` response at `0x00223d7c`; plus zbus request/response helpers).
- **Decompiler observations:** 2,420 lines. The function creates a session (`CreateSession`), conditionally calls `SelectDevices` for RemoteDesktop, calls `SelectSources` once with `cursor_mode`/`types` and falls back to a second `SelectSources` without cursor mode on error (source behavior), calls `Start`, iterates parsed `streams`, then calls `OpenPipeWireRemote` and deserializes the owned FD. Ghidra renders literal `"SelectSources"` at lines 324, 441 and `"OpenPipeWireRemote"` at line 1818; it also shows `"handle_token"`, `"types"`, `"cursor_mode"`, `"session_handle"` and related portal serialization strings in decompiled code.
- **Verified string references:**
  - `0x0012d865` `"Private mode needs a window, and a whole screen was picked"` at `0x00223c4e` (copied via four `MOVUPS` chunks, error struct stored at `-1` sentinel).
  - Around `0x00223bf7`–`0x00223c17`, the code tests a stream's private flag and compares a source-type field with `2` (`CMP EAX, 0x2`) before taking the refusal branch, corresponding to `SOURCE_WINDOW`.
  - `0x0012d853` `"OpenPipeWireRemote"`; `0x0012d837` `"the portal started no stream"`; `0x0012d7e1` `"org.freedesktop.portal.ScreenCast"`; `0x0012d7bd` `"no session handle"` (observed via `list_strings`/rodata reads).
- **Source correlation:** `clients/linux/src/portal_dbus.rs:138-190` (`Portal::start`), `clients/linux/src/portal.rs` (source type constants: `SOURCE_MONITOR=1`, `SOURCE_WINDOW=2`, portal names/paths). Zbus crate path in binary is `zbus-5.13.2` (seen in panic path strings).

### 4.6 `FUN_00228130` — `start_shortcut_monitor`

- **Call graph:** Sole caller `FUN_00216460`. Calls `FUN_002208c0` at decompile line 278 (portal connection/session path), request helper `FUN_00237690` with literal `"ResponseHTTP/1.0"` at line 615 and `"Activated"` at line 1735, plus zbus signal/thread helpers.
- **Decompiler observations:** 1,868 lines. Builds a portal session, binds shortcuts with description and preferred trigger properties, validates bound shortcuts, subscribes to `Activated`, and spawns a thread whose name is `"freefall-stop-shortcut"`. Decompiled code shows the expected `BindShortcuts`/`Activated` sequence; string `"Stop Freefall (everything it is doing)"` is present at `0x0012dc91`.
- **Verified string references:**
  - `0x0012d6bc` `"freefall-stop"` loaded at `0x002284b4` and stored as pointer with length `0xd` at `0x002284bb`.
  - `0x0012dcfd` `"freefall-stop-shortcut"` at `0x0022ac52` (thread name string; the first 16 bytes are loaded via `MOVDQU` from the rodata literal and the tail `"shortcut"` is stored via the immediate `0x74756374726f6873` at offset `0xe`, producing the 22-byte name).
  - Decompiled literal `"Activated"` at line 1735.
- **Source correlation:** `clients/linux/src/portal_dbus.rs:474-527` (`start_shortcut_monitor`: GlobalShortcuts session, `BindShortcuts`, `parse_shortcuts`, `bound_trigger`, `Activated` subscription, thread name), `clients/linux/src/monitor.rs:52-83` (`STOP_SHORTCUT_ID = "freefall-stop"`, `STOP_SHORTCUT_TRIGGER = "LOGO+Escape"`, `shortcut_activated`, `bound_trigger`, `stop_events` yielding two Escape events). Only a compositor-bound shortcut with non-empty trigger description counts as a stop; otherwise `require_monitor` refuses acting modes (`lib.rs:84-93`).

### 4.7 `FUN_001eaf60` — `pw::PipeWireFrames::start`

- **Call graph:** Ghidra reports no direct callers (the function is reached through Rust trait-object/vtable or inlined dispatch in `lib.rs::frame_source`); callees include 10 direct imported `pw_*` symbols from `libpipewire-0.3` (the binary has 19 `pw_*` imports in total).
- **Decompiler observations:** 706 lines. Sets up a PipeWire main loop, context, and connection from the portal-provided FD; creates a stream with properties `"Video"`, `"Capture"`, `"Screen"` and stream name `"freefall-capture"`; connects stream, runs `pw_main_loop_run` on the thread, and destroys resources on exit. Observed decompiled lines:
  - line 188 `pw_context_connect_fd(...)`;
  - line 252 `pw_stream_new(...)`;
  - line 578 `pw_stream_connect(..., 0, node, 5, ...)`;
  - line 601 `pw_main_loop_run(...)`;
  - line 609 `pw_stream_destroy(...)`.
  - Lines 237/241 set properties `"Capture"` and `"Screen"`; line 243 allocates/constructs `"freefall-capture"` (string at `0x00112830`, ref `0x001eb1af`).
- **Import evidence:** `list_program_items(kind="imports")` returned 151 imports; matched PipeWire symbols are `pw_init`, `pw_main_loop_new`, `pw_main_loop_get_loop`, `pw_main_loop_run`, `pw_main_loop_destroy`, `pw_main_loop_quit`, `pw_context_new`, `pw_context_connect_fd`, `pw_context_destroy`, `pw_core_disconnect`, `pw_properties_new`, `pw_properties_free`, `pw_properties_set`, `pw_stream_new`, `pw_stream_add_listener`, `pw_stream_connect`, `pw_stream_destroy`, `pw_stream_dequeue_buffer`, `pw_stream_queue_buffer`. This confirms the `pipewire` feature was enabled in the shipped AppImage build.
- **Source correlation:** `clients/linux/src/pw.rs:56-225` (`PipeWireFrames::start`: thread `"freefall-pipewire"`, `pw::init`, main loop/context, `connect_fd_rc`, `StreamBox::new` with `"freefall-capture"` and `Video`/`Capture`/`Screen` properties, `pw_stream_connect`, format parse/process callbacks). Note the thread-name string `"freefall-pipewire"` exists at `0x0012d902` in rodata; the visible literal in `FUN_001eaf60` is stream name `"freefall-capture"` at `0x00112830`.

### 4.8 `FUN_002cb810` — `Client::capture_once` / privacy frame guard

- **Call graph:** Callers `FUN_002c03f0` (`run_with_output`) and `FUN_002cd2a0` (`wait_for_task` path), matching source where `capture_once` is called during initial capture and periodic task refresh. It calls backend capture and frame-serialization/send helpers, plus privacy/guard logic inlined.
- **Decompiler observations:** 736 lines. Decompiled body includes capture-plan/backend calls (`FUN_002ce950`, `FUN_002cf6a0`, `FUN_001e2260`, `FUN_001e5390`), error-string formatting (`FUN_00197790` at line 710 with a log/error builder `FUN_002ce8f0` at line 711), and guard failure branches that stop sending. Because Rust LTO inlined privacy methods, the guard string comparisons appear as instruction-level data loads in disassembly rather than named decompiler symbols.
- **Verified guard evidence (disassembly and xrefs):**
  - At `0x002cbd68`: `LEA RDX, [0x001280d4]` with length `0x1f` (`"frame not from the bound target"`). Before it, `0x002cbd5c` checks a mode/tag value `0x1`; `0x002cbd75` compares owner/`Option` discriminant, `0x002cbd7e` compares a 32-bit pid field (`[RAX+0x118]`), `0x002cbd8a` compares a 64-bit start-time field (`[RAX+0x110]`), then `0x002cbda5` calls a process-probe vtable method. If the process-start check fails it jumps to `0x002cbed7`.
  - At `0x002cbed7`: `LEA RDX, [0x001280b1]` with length `0x23` (`"target exited or its pid was reused"`). The code copies the chosen reason into an allocated string and stores pointer/length fields back into the client object (`0x002cbf05`–`0x002cbf1e`), latching the tripped guard.
  - Relevant strings exist at `0x001280d4` and `0x001280b1`; source contains matching constants in `clients/core/src/privacy.rs:173-190`.
- **Source correlation:** `clients/core/src/session.rs:187-244` (`capture_once`: skip when stopped/guard tripped, refresh, bounds, `privacy::plan_capture`, grab, `guard.allow`, `media::encode` binary send, `frame.meta`, `send_table` in Private mode); `clients/core/src/privacy.rs:173-190` (`FrameGuard::allow` exact two reason strings and latch behavior), `:108-146` (`plan_capture` full-screen vs Private target-only crops/padding, refusal when no target window), `:223-269` (`element_table` drops `n.secure` and other-process owners).

## 5. Security, Privacy, and Architecture Insights

### 5.1 CLI and lifecycle
- Native Linux client is deliberately minimal: flags parsed in `FUN_002bd500` match `runner::parse_args` (`--fake`, `--brain`, `--text`, `--mode`, `--private`, `--seconds`, `--help`/`-h`). `--mode` accepts `dry-run`, `background`, `guide`, `drive`; `drive` is always refused for this headless client (`runner.rs:63-65`, binary string `0x00128219`).
- Default mode is dry-run (`runner.rs:32-39`); `--fake` uses fake backends and skips the OS disclosure; real path prints disclosure (`lib.rs:63-73`, string `"your full screen (display 1)"` at `0x0012d712`, and `"Freefall is sharing ..."` pieces in rodata) before backend startup.
- Real `--private` requires an app binding resolved by process names/`pid:N`; the target binding is PID + `/proc/<pid>/stat` start time (`linux/src/proc.rs:9-28`; binary strings `/proc/`, `/comm`, `/go` path handling at `0x0011b962` region; `target.rs:17-50`). Resolver refuses ambiguous multiple instances and empty names (strings `--private needs an app name`, `pid:N needs a number`, `running instances; pick one with --private pid:N`).

### 5.2 Brain/network protocol
- Transport is plain `ws://` only, loopback-only (`127.0.0.1`, `::1`, `localhost`), endpoint path `/v1/session`, no URL credentials. `WsTransport::connect` in `FUN_001c2ef0` rejects non-`ws://` before DNS/connect; source uses tungstenite 0.30.0 (crate path visible in `.rodata`) over `TcpStream` with connect/read timeouts (`transport.rs:31-68`).
- JSON envelopes are built/parsed with `serde`/`serde_json` (crate paths visible in `.rodata`; `"envelope serializes"`, `"payload serializes"` strings; serde type metadata strings `struct Envelope with 5 elements`, `struct WireCommand with 7 elements`, `struct Commands with 1 element`, `struct ConfirmRequest with 4 elements`, `struct Say with 1 element`, `struct ErrorEvent with 2 elements`, `struct AxQuery with 2 elements`, `struct TaskUpdated with 3 elements`, `struct SessionCreated with 4 elements`, etc.). Client event strings observed in `.rodata` include `media.frame.meta`, `computer.input.nack`, `computer.command.results`, `input.text.append` (e.g. `0x0012dc5a`), and error strings `"brain closed the session"` `0x0012dc09` and `"no session.created from the brain"` `0x0012dc21`.
- Media framing is binary WebSocket messages; source `clients/core/src/media.rs:1-45` defines 13-byte big-endian header `[u8 kind][f64 ts][u32 seq]` with `ScreenFrame=1` and JPEG payload; `catch_unwind`/state handling is in session/client. (Binary evidence for media path is through `media.frame.meta` string and capture/send code; exact header bytes are source-correlated, not separately disassembled here.)
- Confirmation flow: `ConfirmRequest` handler in source `session.rs:322-331` computes `approved = cfg.confirm == ConfirmPolicy::Approve && !stopped` and sends `ConfirmReply { confirm_id, approved }` with event `confirm.reply`. Binary evidence: `confirm_id` string `0x0012d5ea` is referenced in `FUN_002c5bb0` at `0x002c9d94` (`LEA RSI, [0x12d5ea]`, `MOV EDX, 0xa`, call `FUN_002c3a20`), followed at `0x002c9db9` by loading `0x00113260` (`"approved"` ASCII, length 8) into `FUN_002d16f0`. Default `ConfirmPolicy` is `Deny` (`safety.rs:123-131`), so this headless client logs and denies by default.
- `FUN_002c5bb0` handling closed connections: disassembly at `0x002c81a6` loads `0x0012dc09` (`"brain closed the session"`) via `MOVDQU` plus immediate `0x6e6f6973736573` (`"session"` tail) and returns error (`-2` sentinel). Its decompilation failure prevented a full decompiled profile, but callers (`FUN_002c03f0`, `FUN_002cd2a0`) and source `session.rs:288-300` match `Client::pump`.

### 5.3 Capture/display/input backends
- **Display selection:** `FUN_00216460` contains inlined `display::detect` behavior (`WAYLAND_DISPLAY`/`DISPLAY` env reads, error `"no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)"` at decompile line 664). Source `display.rs:13-23` prefers Wayland when `XDG_SESSION_TYPE=wayland` or non-empty `WAYLAND_DISPLAY`, else X11 when `XDG_SESSION_TYPE=x11`/`DISPLAY`; `None` refuses startup.
- **X11 / Private mode:** Source uses x11rb 0.13.2 features Composite, Damage, RandR, XInput, XTest (`clients/linux/Cargo.toml`; crate path `x11rb-0.13.2` in binary). `FUN_00216460` refuses Private mode without Composite/Damage (`0x0012da94`); source checks Composite `0.4` and Damage `1.1` (`x11.rs:330-343`). `X11Capture::private` (`x11.rs:446-512`) pastes only the target's own window pixmaps onto a black canvas, requires Damage paint coverage (`PaintTracker`), and returns no frame rather than falling back to root on any failure; source strings `"no Composite or Damage"` `0x0012dae7`, `"window outside the plan"` `0x0012dafd`, and `"Private mode without a bound target"` `0x0012d913` are present in binary memory; `no target pixels` also appears in the binary string scan.
- **Wayland / portals:** `FUN_00220ca0` implements ScreenCast/RemoteDesktop session setup with `SelectDevices`, `SelectSources`, `Start`, `OpenPipeWireRemote`; session creation uses ScreenCast by default and RemoteDesktop when drive mode is requested (source `portal_dbus.rs:141-168`). Private mode rejects non-window streams at `0x00223c4e` / compare `2`. Frames come from PipeWire via `FUN_001eaf60` (feature compiled in); drive input uses RemoteDesktop notifications (strings `portal-remote-desktop`, `NotifyPointerMotionAbsolute`, `NotifyPointerButton`, `NotifyPointerAxisDiscrete`, `NotifyKeyboardKeysym` observed in `.rodata` around `0x0012e0f0`–`0x0012e1c0`).
- **AT-SPI/accessibility:** AT-SPI is connected only for Private mode in `linux::build` (`lib.rs:178-185`); full-screen uses `NoAccessibility` so no accessibility bus/tree is touched. AT-SPI D-Bus interfaces (`org.a11y.Bus`, `org.a11y.atspi.Accessible`, `Text`, `EditableText`, `Action`, `Component`, `GetConnectionUnixProcessID`) appear in binary strings. Source walker checks the bus connection PID against target binding and re-checks process start time for each bus name, caps at 3000 nodes/48 depth/500 chars, skips non-SHOWING, and never reads password text (`atspi.rs:20-40, 78-96, 126-128, 159-160, 229-268`).

### 5.4 Privacy/password/stop/safety gates
- **Password-field handling:** Decompiled `FUN_002979d0` (`atspi::to_ax` with inlined `role`/`secure` logic) contains explicit immediate-byte handling for `"password text"` (malloc 0xd; stores qwords `0x64726f7773736170` = `password` and `0x747865742064726f` = `ord text`, then checks them) and disassembly at `0x00297cfb`–`0x00297d1f` compares `"toggle button"`/`"push button"` immediates (`0x6220656c67676f74` / `0x6e6f747475622065`). These literals are not present as separate `.rodata` strings because LLVM emitted immediate constants. Source `atspi.rs:20-40` maps `"password text"` to `("field", true)` and `to_ax` (`:78-96`) clears `value` and `children` for secure nodes; `NodeInfo::secure` (`:126-128`) also checks numeric `ROLE_PASSWORD_TEXT=40`. `privacy::element_table` (`privacy.rs:223-269`) drops secure nodes and their entire subtrees and drops other-process owners. Thus password handling is client-side deny-by-construction, not just brain-side filtering.
- **Private-mode frame guard:** Source `FrameGuard::allow` (`privacy.rs:173-190`) and binary `FUN_002cb810` assembly (`0x002cbd68`/`0x002cbed7`) latch failure on (a) frame owner not bound target, (b) `/proc` start time mismatch (PID reuse/exit), stopping all later capture. `plan_capture` (`privacy.rs:108-146`) refuses when target has no on-screen window with `NoTargetWindow`; portal source check and X11 Composite/Damage checks enforce fail-closed behavior.
- **Stop shortcut & Esc twice:** Portal stop shortcut (`FUN_00228130`) binds `freefall-stop` with description `"Stop Freefall (everything it is doing)"`, validates a non-empty compositor trigger (`bound_trigger`), and forwards only matching session `Activated` signals to a channel; `monitor::shortcut_activated("freefall-stop")` produces `Signal::Stop`, which `ChannelMonitor::drain` converts into two Escape events (`monitor.rs:65-91`). X11 monitor `start_monitor` (`x11.rs:726-768`) selects XInput2 raw key/button/motion events on root and spawns `"freefall-xi2-monitor"`; XTest device events are tagged with `EVENT_TAG = 0x05C7_D1FE` (`safety.rs:9`, `monitor.rs:29-43`). `FUN_002cd980` disassembly at `0x002cdaab`–`0x002cdb62` compares event tag against `0x05c7d1fe` (ignores agent-tagged input), checks the double-Escape timing window against stored timestamp, and constructs `"Esc pressed twice"` at `0x001280a0` when triggered, matching `safety.rs:33-43,96-110` (`KillSwitch::on_escape`, `InputArbiter::observe`). Acting modes without a working monitor are refused by `require_monitor` (`lib.rs:84-93`).
- **Mode safety gate:** Source `safety::check_mode` (`safety.rs:139-158`) rejects mismatched command/session mode (`"bad_command: mode {} in a {} session"`), rejects all acting lines in Guide (`"bad_command: guide mode never acts"`), requires bound target for Background (`"no_target_app"`), requires `drive_consent` for Drive (`"bad_command: drive needs consent"`), and is called from `Client::run` before element/input execution (`session.rs:416-426`). Binary retains rodata strings `"bad_command: mode "` at `0x0011dbcf`, `"bad_command: guide mode never acts"` inside blob at `0x0012826a`, and `"bad_command: drive needs consent"` at `0x00116520` (exact string starts verified by byte search; direct xrefs were not surfaced by `get_xrefs_to`/`search_instructions`, likely static/format or inlined paths). `"no_target_app"` is not an ASCII `.rodata` string in the binary (short literals can be immediates as shown by `password text`), so its absence from `strings` does not prove absence from code.
- **Architecture insight for OpenSkydive:** The security boundary is two-sided: client-side scope/frame/password/safety gates plus local-only loopback WS transport; the client intentionally refuses Drive mode in this headless build, defaults to dry-run/deny confirmation, requires a bound target for Private mode, and treats capture ownership/PID-reuse as latched failures. Reimplementation should preserve these deny-by-default behaviors, the Private-mode no-fallback rule, loopback-only URL validation, and explicit stop-monitor requirement.

## 6. Binary vs Source Observations and Limitations

### 6.1 Confirmed mapping and discrepancies
- Rust panic/source path strings in `.rodata` (verified via Ghidra memory reads) confirm Rust build with source files:
  - `linux/src/proc.rs` at `0x0011b962` (also found by `search_strings`), `linux/src/x11.rs` at `0x0011fc1a`, `linux/src/pixels.rs` at `0x00120354`.
  - `core/src/protocol.rs` at `0x0011dc5b`, `core/src/session.rs` at `0x0011ee3b`, `core/src/fakes.rs` at `0x0011f3d3`, `core/src/lines.rs` at `0x0011fc08`. The current checkout has `clients/core/src/...` and `clients/protocol/src/lib.rs`, with no `clients/core/src/protocol.rs`; the binary's `core/src/protocol.rs` path shows the build used a different/earlier source layout (or build-root path rewrite), so exact commit-level identity is not proven even though behavior and strings align closely.
- Compiler/runtime fingerprints: Rust source path prefix `/rustc/48a229ceaefd4985c50990b14116b6d856af0985/library/...`; vendored crate paths include `tungstenite-0.30.0`, `zbus-5.13.2`, `x11rb-0.13.2`, `pipewire-0.9.2`, `serde_json-1.0.157`, `jpeg-encoder-0.6.1`, `rustix-1.1.6`; `.comment` has GCC Ubuntu 15.2.0 (linked gcc/build artifact) and `.interp` `ld-linux-x86-64.so.2`; dynamic imports include `libpipewire-0.3` `pw_*` symbols, confirming `pipewire` feature enabled (not just source cfg).
- Some literals are absent from Ghidra `search_strings`/`strings` because of merged rodata or immediate emission (e.g., `"password text"`, `"toggle button"`, `"no_target_app"`, `"stale_target"`, and some event-kind strings like `"confirm.reply"`/`"computer.commands"` were not found as standalone ASCII in the binary scan). This is a static-search limitation, not proof of dead code or source mismatch; `password text`/`toggle button` are clearly present in instruction immediates (`FUN_002979d0`) and `bad_command: guide mode never acts`/`drive needs consent` are present in merged rodata.

### 6.2 Static-only and stripped-binary limitations
- Binary is stripped: no Rust symbol names, generic monomorph names, type names, or source line metadata in symbols; all `FUN_*` names are Ghidra placeholders. Roles are inferred from strings, cross-references, call graph shape, and source correlation, not symbol lookup.
- Decompiler output is noisy Rust/LTO machine code (many stack temporaries, exception/try handlers, inlined zbus/serde/tungstenite helpers, large function bodies up to ~17 KB (`FUN_001c2ef0` spans 17,124 bytes, `0x001c2ef0`–`0x001c720c`; `FUN_00220ca0` is 14,386 bytes)). `FUN_002c5bb0` could not be decompiled due to Ghidra `Bad instruction count exceeded` overlap at `0x002dcaf9`/`0x002dcafa`; its confirmation/closed-session evidence was obtained from disassembly and string refs only.
- `search_instructions` covers analyzed instructions only; some literal references through static format-argument tables or uninstrumented paths were not resolved, and some strings exist in merged rodata with no NUL boundaries, requiring byte-offset inspection.
- Static analysis cannot prove runtime behavior on a particular X11/Wayland/portal compositor, cannot validate dynamic library versions present on a user's machine, cannot prove cryptographic/network runtime properties (e.g., TLS not relevant here since `wss://` rejected), and cannot observe actual user-input timing or brain interactions. No runtime execution or dynamic tracing was performed.
- Source clone commit `2c67a77` provides strong correlation for all profiled modules, but the binary's `core/src/protocol.rs` path and possible build-time differences mean source line numbers are references to the clone, not guaranteed exact binary line numbers. No runtime secrets or user data were inspected.

## 7. Exact Commands/Tool Calls and Results Summary

Representative Ghidra MCP calls/results (all against open program `/freefall-linux`):

1. `list_open_programs({})` -> `freefall-linux` current, path `/freefall-linux`, executable `/tmp/opencode/freefall-appimage/squashfs-root/usr/bin/freefall-linux`, language `x86:LE:64:default`, base `00100000`, memory size `3333932`, function count `2812`.
2. `get_metadata({program:"freefall-linux"})` -> architecture `x86`, compiler `gcc`, address size 64, endian little, 33 memory blocks, 2812 functions, 27013 symbols.
3. `list_program_items({program:"freefall-linux", kind:"segments"})` -> 33 segments including `.rodata 00111bc0..00141ce7`, `.text 00195900..004209ed`, `.data 0042e600..0042f55f`, `EXTERNAL` etc.
4. `list_program_items({program:"freefall-linux", kind:"imports", limit:400})` -> 151 imports; filtered matches included 19 `pw_*` PipeWire symbols plus libc `recv`, `send`, `socket`, `connect`, `socketpair`.
5. `search_strings({search_term:"linux/src", ...})` -> 3 matches: `0011b962 linux/src/proc.rs`, `0011fc1a linux/src/x11.rs`, `00120354 linux/src/pixels.rs`. Phrase queries such as `"usage:"`, `"Private mode"`, `"only ws://"`, `"computer.commands"`, `"confirm.reply"` returned 0 because strings are merged/unlisted/inline; resolved by direct `inspect_memory_content` byte scans plus `get_xrefs_to`/`search_instructions`/disassembly.
6. `inspect_memory_content` chunk reads (e.g., `0012d400`, `0012da80`, `0012dc00`, `00128000`–`00128360`, `0011c100`, `0011dc5b`, `0011c18c`) -> exact literal offsets:
   - `0012814e ws://127.0.0.1:8765/v1/session`, `0012816c usage: --fake ...`, `001281d6 seconds must be a number`, `001281ee mode is dry-run, background, guide or drive`, `00128219 drive mode needs the app's consent flow...`, `00128291 only ws:// ...`, `001282c4 bad brain address`, `001282d5 the brain must be on this machine (loopback)`, `00128301 no credentials in the brain URL`.
   - `0012d5ea confirm_id`, `0012d6bc freefall-stop`, `0012d6fa org.a11y.atspi.Component`, `0012d712 your full screen (display 1)`, `0012d72e org.a11y.Bus`, `0012d865 Private mode needs a window, and a whole screen was picked`, `0012da94 Private mode needs the X Composite and Damage extensions, which this X server lacks`, `0012dc09 brain closed the session`, `0012dc21 no session.created from the brain`, `0012dc42 computer.command.results`, `0012dc5a input.text.append`, `0012dc91 Stop Freefall (everything it is doing)`, `0012dcfd freefall-stop-shortcut`, `0012dd13 freefall-xi2-monitor`, `0012dd27 the X server lacks XInput 2`.
   - `0011c18c Private mode needs the AT-SPI bus (at-spi2-core): `, `00113260 approved`, `00112830 freefall-capture`, `001280a0 Esc pressed twice`, `001280b1 target exited or its pid was reused`, `001280d4 frame not from the bound target`.
   - path strings: `0011dc5b core/src/protocol.rs`, `0011ee3b core/src/session.rs`, `0011f3d3 core/src/fakes.rs`, `0011fc08 core/src/lines.rs`, `0011b962 linux/src/proc.rs`, `0011fc1a linux/src/x11.rs`, `00120354 linux/src/pixels.rs`.
7. `get_xrefs_to` key results:
   - `0012d865` -> `00223c4e READ FUN_00220ca0`; `0012dc09` -> `002c81a6 READ FUN_002c5bb0`; `0012d6bc` -> `002284b4`, `002284bb` in `FUN_00228130`; `00112830` -> `001eb1af FUN_001eaf60`; `0012d5ea` -> `001cf3c3`, `001cf3ca`, `002c9d94` (latter inside `FUN_002c5bb0`).
   - `0012816c` -> `002bf7e6 FUN_002bd500`; `0012814e` -> `002bd819 FUN_002bd500`; `001281ee` -> `002bf874 FUN_002bd500`; `00128219` -> `002beb14 FUN_002bd500`; `001281d6` -> `002be501 FUN_002bd500`.
   - `00128291` -> `001c2f48 FUN_001c2ef0`; `001282c4` -> `001c3a86 FUN_001c2ef0`; `001282d5` -> `001c3ad9 FUN_001c2ef0`; `00128301` -> `001c365e FUN_001c2ef0`.
   - `0012dc21` -> `002c1f08 FUN_002c03f0`; `0012dc5a` -> `002c22e9 FUN_002c03f0`; `0012da94` -> `00218c7f FUN_00216460`; `0012dd13` -> `00218faf FUN_00216460`; `0012dd27` -> `00218851 FUN_00216460`; `0012dcfd` -> `0022ac52 FUN_00228130`.
   - `001280d4`/`001280b1` -> `002cbd68`/`002cbed7` in `FUN_002cb810`; `001280a0` -> `002cdb2a FUN_002cd980`.
8. `search_instructions`:
   - Scanned 538,694–538,771 analyzed instructions per call.
   - `operand_pattern:"12d5ea"` -> `001cf3c3 LEA RAX,[0x12d5ea]` and `002c9d94 LEA RSI,[0x12d5ea]`.
   - `operand_pattern:"1280d4"` -> `002cbd68 LEA RDX,[0x1280d4]`; `1280b1` -> `002cbed7 LEA RDX,[0x1280b1]`.
   - `operand_pattern:"11dbcf"`/`"11c18c"` -> no matches (static/format_args/indirect limitation noted).
9. `get_functions` decompilation summary (fields `decompiled_code`, callers/callees):
   - `0x002bd500` (`FUN_002bd500`) -> 1,545 decompiled lines; calls `FUN_00216460` line 915, `FUN_002c03f0` lines 1038/1498.
   - `0x001c2ef0` -> 2,608 lines; caller `FUN_002c03f0`.
   - `0x002c03f0` -> 1,741 lines; calls `FUN_001c2ef0` line 492, `FUN_002c5bb0` line 1334.
   - `0x00216460` -> 1,991 lines; calls `FUN_00220ca0` line 761, `FUN_00228130` line 847; literal strings at lines 664 and 1413.
   - `0x00220ca0` -> 2,420 lines; `SelectSources` lines 324/441, `OpenPipeWireRemote` line 1818.
   - `0x00228130` -> 1,868 lines; `"ResponseHTTP/1.0"` line 615, `"Activated"` line 1735.
   - `0x001eaf60` -> 706 lines; `pw_context_connect_fd` line 188, `pw_stream_new` line 252, `pw_stream_connect` line 578, `pw_main_loop_run` line 601, `pw_stream_destroy` line 609.
   - `0x002cb810` -> 736 lines; guard/error paths around lines 592–711; caller list `FUN_002c03f0`, `FUN_002cd2a0`.
   - `0x002c5bb0` -> `decompile_failed: true`, error `Low-level Error: Bad instruction count exceeded ... Instruction at (ram,0x002dcafa) overlaps instruction at (ram,0x002dcaf9)`; callers `FUN_002c03f0`, `FUN_002cd2a0`; analyzed with disassembly at `0x002c81a6` (`brain closed the session`) and `0x002c9d94` (`confirm_id`).
   - `0x002cb810` guard evidence from disassembly ranges around `0x002cbd00`–`0x002cbf30`.
   - `0x002979d0` (`atspi::to_ax` inference) decompiled 652 lines; immediate constants for `password text`/`toggle button`/`push button` at disassembly `0x00297ccb`–`0x00297d35`.
10. Source correlation commands (read-only in `/tmp/opencode/freefall-analysis`): `git log -1 --oneline` -> `2c67a77 Freefall 0.2.0...`; `grep -n`/`nl -ba` against `clients/core/src/{runner,transport,session,safety,privacy,media}.rs`, `clients/linux/src/{lib,x11,portal_dbus,portal,pw,monitor,atspi,atspi_dbus,display,target,proc,input,keysyms,windows,pixels,ax}.rs`, `clients/protocol/src/lib.rs`; no source files were edited.

## 8. Independent verification (2026-12-16)

Twelve read-only `ghidra-mcp` queries were run against the existing server/project (`GhidraMcpTest`, PID 132810, port 8089, health check OK). They reproduced:

- Artifact hash, project/program metadata, and server health: base `0x00100000`, 33 blocks, 3,333,932 bytes, 2,812 functions, 27,013 symbols, 151 imports including 19 `pw_*`.
- Function body ranges, caller lists, and callee lists.
- 25 string cross-references.
- The immediate `0x64726f7773736170` ("password" little-endian) at `0x00297cdc` in `FUN_002979d0`.

Ghidra reports `unsaved_changes: true` from the import/analysis; the read-only audit added no repository changes. Decompiled line-count claims for large functions were not independently re-decompiled.
