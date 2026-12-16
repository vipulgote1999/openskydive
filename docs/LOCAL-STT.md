# Local Speech-to-Text (Hex Parakeet Unified English)

OpenSkydive now uses the user's local **Hex** speech model as the default
local STT backend for both voice-entry paths:

- CLI / overlay voice input: `openskydive.voice.resolve_speech_input()`
- Web and Tk GUI listening: `openskydive.gui_voice.VoiceTranscriber`

No cloud service is involved by OpenSkydive. Audio is temporary, local-only,
and the temp WAV is deleted on completion, failure, or timeout (via
`finally`). Hex settings, history, vocabulary, and downloaded models are
never modified — only `hex transcribe` is invoked.

## Chosen model

From the user's Hex app v3.8.1 (`hex --version` → `hex 3.8.1`):

| Field | Value |
| --- | --- |
| Hex UI name | **Parakeet Unified English** |
| Badge | **Recommended** |
| Latency label | **No wait** |
| Accuracy label | **1 in 63 wrong words** |
| Language | English (`en`) |
| Vocabulary | Reads vocabulary (`bias`) |
| State | **In use** (selected) |
| Hex model id | `parakeet_unified_en` |
| CLI binary | `/usr/bin/hex` |
| GGUF path | `/home/vipul/.local/share/hex/models/parakeet-unified-en-0.6b-Q8_0.gguf` |
| GGUF size | 731,357,568 bytes (~697.6 MiB; Hex UI shows `731 MB`, Q8_0) |
| VAD model | `/home/vipul/.local/share/hex/models/silero-vad-v6.2-F32.gguf` (1,241,056 bytes) |

`hex model list --json` reports the same model as installed, selected,
streaming, architecture `parakeet`, realtime `163.0`.

### Why Hex Parakeet Unified English over Orca Parakeet TDT v3

The user's explicit decision: go with the better Hex model and integrate
that into the OpenSkydive STT flow.

- Hex is a first-class CLI on this machine (`/usr/bin/hex transcribe --json
  -- <audio>`), works warm via the running service and cold when the service
  is stopped, and already has **Parakeet Unified English** selected as the
  recommended/in-use English model in the user's Hex app.
- Orca's equivalent model
  (`~/.config/orca/speech-models/parakeet-tdt-0.6b-v3-int8/parakeet-tdt-0.6b-v3-Q8_0.gguf`,
  739,508,576 bytes) has no Orca CLI file-transcription command; the earlier
  probe had to call Orca's bundled `transcribe-cpp` Node engine through a
  custom JS bridge. That was slower to maintain and not the user's chosen
  Hex model, so `scripts/orca_stt.py` and `tests/test_orca_stt.py` were
  removed. Hex is both the user's choice and a cleaner local integration.

## Architecture and integration points

1. **`openskydive/hex_stt.py`** (new, stdlib only)
   - `find_hex()`: `HEX_BIN` override, then `PATH` (`shutil.which`).
   - `models_dir()` / `local_model_file()` / `is_available()`: verifies a
     local speech GGUF exists under `HEX_MODELS_DIR` or
     `$XDG_DATA_HOME/hex/models` / `~/.local/share/hex/models`. Prefers the
     exact `parakeet-unified-en-0.6b-Q8_0.gguf` file; otherwise accepts
     `.gguf` files whose lowercase filename starts with a known speech
     prefix (`parakeet`, `whisper`, or `speech`) and ignores VAD (`silero*`
     / containing `vad`) and unrelated GGUFs. This is a filename-based
     availability heuristic (it does not invoke `hex model list --json`):
     an arbitrary or unsupported GGUF is not treated as an available speech
     backend, and a custom speech model must follow one of those prefixes
     unless it uses the default filename. `HEX_MODELS_DIR` still overrides
     the directory.
   - `transcribe()`: runs
     `hex transcribe --json [--model M] [--language L] -- <audio>`,
     parses Hex's versioned JSON (`status: "transcript"` → `text`,
     `status: "error"` → `RuntimeError` with code/message; unknown output
     reports the exit code plus a bounded, redacted detail), with timeout
     and clear missing-binary / missing-audio errors.
     - **Busy retry**: only a parsed JSON error with `code == "busy"` is
       retried — default 2 retries (3 total attempts) with 0.2 s backoff,
       configurable via `busy_retries` / `busy_backoff` and an injectable
       `sleep` for tests. If it is still busy, it raises a clear bounded
       `busy after 3 attempts` error. Other errors fail immediately. There
       is no process-wide or cross-process single-flight lock; concurrent
       callers rely on this bounded retry (and Hex's own busy response).
     - **Error sanitization**: error messages are passed through
       `openskydive.redact.redact()` (scrubbing configured env secret
       values and credential-shaped tokens/URLs) and bounded to 300
       characters. Structured JSON errors keep the useful `code` and
       message; non-JSON subprocess failures report the exit code plus
       redacted, bounded stderr/stdout detail (or just the exit code when
       empty). This bounds/redacts secrets but is not a guarantee against
       every arbitrary diagnostic path or text string.
     - **Timeout**: `DEFAULT_TIMEOUT` is 30 s; override with the `timeout`
       argument or `OPENSKYDIVE_HEX_TIMEOUT` (positive seconds). A timeout
       raises `hex transcribe timed out after N s`.
   - `transcribe_pcm()` / `pcm_to_wav()`: writes raw 16 kHz mono s16le PCM
     to a temp WAV, invokes `transcribe()`, and unlinks the temp WAV in
     `finally` on success, failure, timeout, or exception (including an
     exception raised by the optional `on_temp_path` callback, which runs
     inside the protected block and lets callers expose `last_audio_path`
     for cleanup verification).
   - `backend_label()`: notice text naming Hex Parakeet Unified English and
     local `hex transcribe`.

2. **`openskydive/voice.py`**
   - `MicSpeechInput` accepts an optional `transcriber` callable
     (`transcribe(path) -> str`) in addition to the external `stt_argv`
     command. Recorder precedence: an explicit `OPENSKYDIVE_RECORD_CMD`
     (with `{out}`) is preferred over `arecord` when set; if it is unset or
     empty, `arecord` on `PATH` is used. The temp WAV is deleted in `finally`
     (success, failure, timeout, or exception).
   - Malformed explicit `OPENSKYDIVE_RECORD_CMD` (invalid shell quoting or a
     command that parses to empty argv) is never silently ignored: if
     `arecord` is available it falls back to `arecord` and includes a
     warning in the notice; otherwise it returns `NullSpeechInput` with a
     clear `invalid OPENSKYDIVE_RECORD_CMD` notice.
   - `resolve_speech_input()`:
     - explicit `OPENSKYDIVE_STT_CMD` (and `OPENSKYDIVE_RECORD_CMD`)
       keeps full precedence unchanged;
     - when `OPENSKYDIVE_STT_CMD` is unset, if Hex is available (binary +
       local speech model) and a recorder exists (`OPENSKYDIVE_RECORD_CMD`
       preferred when set, otherwise `arecord` on `PATH`), returns a
       `MicSpeechInput` backed by `hex_stt.transcribe` with notice:
       `mic speech input (recorder arecord, STT Hex Parakeet Unified English via local `hex transcribe`); audio deleted after transcription`;
     - if no recorder, or Hex/model unavailable, returns `NullSpeechInput`
       with the existing helpful
       `speech input unavailable (set OPENSKYDIVE_STT_CMD ...)` notice.

3. **`openskydive/gui_voice.py`**
   - `VoiceTranscriber` accepts `backend=None` and reads
     `OPENSKYDIVE_GUI_STT=auto|hex|whisper` (default `auto`). Unknown values
     (e.g. a typo such as `hexx`) log a warning (`unknown
     OPENSKYDIVE_GUI_STT=...; using auto`) and behave as `auto`.
   - `auto`: prefers Hex when available; writes the segment PCM to a temp
     WAV via `hex_stt.transcribe_pcm` with a safe default timeout (15 s,
     overridable by `OPENSKYDIVE_HEX_TIMEOUT`), deletes the WAV on
     completion/failure/timeout, and on Hex failure logs the redacted error
     then falls back to the existing in-process faster-whisper path
     (`small.en`, CPU int8, local HF cache).
   - `hex`: uses Hex only; failure logs and returns empty (no whisper load).
   - `whisper`: skips Hex entirely (used by existing whisper unit tests).
   - `model_factory` injection is preserved for faster-whisper tests.
   - `GuiVoiceListener` is unchanged, so both Tk (`gui.py`) and web
     (`webui.py`) listeners pick up Hex automatically with no CLI edits.

4. **`scripts/hex_stt.py`**
   - Now a thin CLI wrapper that adds the repo root to `sys.path` and reuses
     `openskydive.hex_stt`, so it works from any working directory.
   - `python3 scripts/hex_stt.py <audio>` prints only the transcript.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `HEX_BIN` | `hex` on `PATH` | Override path to the Hex executable. |
| `HEX_MODELS_DIR` | `$XDG_DATA_HOME/hex/models` or `~/.local/share/hex/models` | Override model directory used for availability checks. |
| `HEX_STT_MODEL` | unset (Hex's selected model, `parakeet_unified_en`) | Passed as `--model` to `hex transcribe`. |
| `OPENSKYDIVE_HEX_TIMEOUT` | unset (`30` s default; GUI passes a `15` s default when unset) | Positive seconds override for the Hex subprocess timeout. |
| `OPENSKYDIVE_GUI_STT` | `auto` | GUI backend: `auto` (Hex then faster-whisper fallback), `hex`, or `whisper`. Unknown values log a warning and use `auto`. |
| `OPENSKYDIVE_STT_CMD` | unset | Explicit CLI/overlay STT command; always takes precedence over Hex auto-discovery. |
| `OPENSKYDIVE_RECORD_CMD` | unset | Explicit recorder template with `{out}`; when set it is preferred over `arecord` for both Hex auto mic input and explicit `OPENSKYDIVE_STT_CMD`. Malformed/empty values fall back to `arecord` with a warning when available, otherwise produce a clear invalid-command notice. |

## Exact commands

```bash
# Direct Hex CLI on a real speech sample (warm running service)
/usr/bin/hex transcribe --json -- /tmp/opencode/e2e/samples/jfk.wav

# On the short UI command sample
/usr/bin/hex transcribe --json -- /tmp/opencode/e2e/samples/tts-center.wav

# Package wrapper (same code used by MicSpeechInput and VoiceTranscriber)
/home/vipul/.local/share/openskydive/venv/bin/python - <<'PY'
from openskydive import hex_stt
print(hex_stt.transcribe("/tmp/opencode/e2e/samples/jfk.wav"))
PY

# Standalone script wrapper from any directory
/home/vipul/.local/share/openskydive/venv/bin/python scripts/hex_stt.py \
  /tmp/opencode/e2e/samples/jfk.wav
```

`hex transcribe --help` confirms: “Works with Hex stopped. Nothing is pasted,
saved to History, or processed.”

## Measured timings and accuracy

Environment: `/usr/bin/hex` 3.8.1, model
`/home/vipul/.local/share/hex/models/parakeet-unified-en-0.6b-Q8_0.gguf`
(731,357,568 bytes), samples from `/tmp/opencode/e2e/samples/`.

Fresh timing summary on this host: **warm ~0.05-0.38 s** across the
samples, and **cold ~1 s**. Exact per-run numbers vary with service state,
load, and caches; the earlier spot measurements below are indicative only,
not guarantees.

### Warm (Hex service running, PID 127598; indicative spot checks)

| Sample | Hex CLI runs (s) | Median (s) | Package wrapper (s) | `scripts/hex_stt.py` (s) |
| --- | --- | --- | --- | --- |
| `jfk.wav` (11.0 s audio) | 0.291, 0.152, 0.158 | **0.158** | 0.160 | 0.178 |
| `tts-center.wav` (1.55 s audio) | 0.053, 0.056, 0.054 | **0.054** | 0.051 | 0.077 |

### Cold (isolated empty `XDG_DATA_HOME`; embedded local API loads model; indicative)

Measured without stopping the user's Hex service by pointing
`XDG_DATA_HOME` at a temporary directory whose `hex/models` symlinked the
installed models (read-only use; temp dir removed afterward):

| Sample | Cold `hex transcribe` (s) |
| --- | --- |
| `tts-center.wav` (`--model parakeet_unified_en`) | **0.977** |
| `jfk.wav` (default selected model) | **1.074** |

### Transcripts / accuracy

- `jfk.wav`:
  `And so, my fellow Americans, ask not what your country can do for you. Ask what you can do for your country.`
- `tts-center.wav`:
  `Click the center of the screen.`
- In-process `VoiceTranscriber()` (auto → Hex) on decoded
  `tts-center.wav` PCM returned `'Click the center of the screen.'`;
  `last_audio_path` `/tmp/openskydive-stt-....wav` did not exist after
  transcription.
- Both samples matched the expected wording/punctuation with zero word
  errors. Hex's own UI estimate for Parakeet Unified English is **1 in 63
  wrong words**.

## Privacy

- OpenSkydive only invokes the local `hex` CLI and does not itself make a
  network STT call; it does not inspect Hex's internal implementation or
  network behavior beyond that CLI invocation.
- CLI/overlay `MicSpeechInput` writes one temp WAV under the system temp
  dir and unlinks it in a `finally` block (completion, failure, timeout, or
  exception).
- GUI `VoiceTranscriber` writes a temp WAV only for the Hex call and unlinks
  it in `finally` (completion/failure/timeout); in-memory PCM chunks are
  never retained. Whisper fallback keeps its existing in-memory-only
  behavior.
- The Hex wrapper only calls `hex transcribe`; it does not run settings,
  vocabulary, history, or model-download mutations.
- No transcript or audio is printed beyond the caller's transcript return;
  error details are redacted (configured secret values and credential-shaped
  tokens/URLs) and bounded to 300 characters, and non-JSON failures include
  the exit code, so noisy subprocess output and common secrets are not
  leaked verbatim.

## Fallback and degradation behavior

- **Explicit `OPENSKYDIVE_STT_CMD`**: always wins; Hex is not consulted.
- **CLI/overlay auto**: requires both Hex binary + local speech GGUF and a
  recorder (`OPENSKYDIVE_RECORD_CMD` when set/preferred, else `arecord`).
  Otherwise returns `NullSpeechInput` with the setup notice; text input still
  works. A malformed `OPENSKYDIVE_RECORD_CMD` falls back to `arecord` with a
  warning when available, else returns a clear invalid-command notice.
- **GUI auto**: if Hex binary/model missing, uses faster-whisper directly;
  if Hex is available but fails at runtime (e.g. model unavailable, timeout,
  or still busy after bounded retries), logs `hex stt error: ...` and
  continues with faster-whisper for that segment. If faster-whisper also
  fails, returns an empty transcript and keeps listening — voice problems
  never crash a session. Unknown `OPENSKYDIVE_GUI_STT` values log a warning
  and behave as `auto`.
- **GUI `hex` explicit**: Hex failures log and return empty without loading
  faster-whisper. **GUI `whisper` explicit**: skips Hex.

## Test evidence

Tests use fake executable shims for `hex`/`arecord` and isolated
`PATH`/`HEX_MODELS_DIR` so they do not depend on the host Hex service:

- `tests/test_hex_stt.py` (17 tests): script wrapper argv/JSON/error/missing
  cases and cwd independence; package exact argv (`--json -- <audio>` and
  model flag), env overrides, error/status handling, bounded and redacted
  failure output, busy retry then success, busy bounded failure attempts,
  timeout default/env resolution, missing binary/audio, model-dir/XDG
  discovery plus unrelated-GGUF rejection, PCM→WAV temp file parameters and
  cleanup on success/failure/callback exception.
- `tests/test_gui_voice.py` (18 tests): existing whisper `model_factory`
  tests (explicit `backend="whisper"`); fake-hex auto test verifying WAV
  header, transcript, deletion and `last_audio_path`; env whisper selection;
  invalid `OPENSKYDIVE_GUI_STT` warning with auto behavior; auto fallback
  when Hex is missing/fails; explicit hex failure without whisper load.
- `tests/test_overlay_voice.py` (48 tests): existing voice/overlay tests
  plus fake `hex` + fake `arecord` auto resolution to
  `MicSpeechInput` with Hex Parakeet Unified English notice, exact Hex argv,
  temp WAV cleanup, explicit `OPENSKYDIVE_STT_CMD` precedence over available
  Hex, valid/malformed `OPENSKYDIVE_RECORD_CMD` fallback/warning behavior,
  and unavailable notices.

Command and result:

```text
$ env -u DISPLAY -u WAYLAND_DISPLAY /home/vipul/.local/share/openskydive/venv/bin/python -m unittest tests.test_hex_stt tests.test_gui_voice tests.test_overlay_voice -q
...ResourceWarning (pre-existing line 116 of test_overlay_voice.py)...
----------------------------------------------------------------------
Ran 83 tests in 5.307s

OK
```
