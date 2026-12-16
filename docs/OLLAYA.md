# Ollaya typed decisions

OpenSkydive can use the local [Ollaya](https://ollaya.dev) daemon as a fast,
typed decision backend for voice addressing checks and other small bounded
questions.  The integration is stdlib-only HTTP; it does not pull models or
start the daemon.

## Model and daemon facts (surveyed 2026-12-16)

- CLI/daemon: `/usr/local/bin/ollaya` `0.12.0`; systemd unit `ollaya.service`
  active; HTTP at `http://127.0.0.1:11435`.
- Store: `/usr/share/ollaya/.ollaya/models`.
- Endpoints used/available: `GET /api/version`, `GET /api/tags`, `GET /api/ps`,
  `GET /api/show`, and `POST /api/decide` (aliases `/v1/systemone` and
  `/v1/decisions`).
- Default model: `laya:multilingual` (primary).  Fallback candidate:
  `decima:small`.
- Ollaya models are text-only ONNX encoders.  There is no image input and no
  screenshot understanding.
- State/context limits: `laya:multilingual` has a 1024-token limit and
  `decima:small` has 512 tokens.  `POST /api/decide` truncates overlong state
  and reports `state_truncated` in the response.
- Requests are serialized one at a time per loaded model.  Queue/load errors
  use JSON `{error, code, detail?}` with codes such as `MODEL_NOT_FOUND` (404),
  `QUEUE_FULL` (503), `OPERATION_IN_PROGRESS` (409), `MODEL_LOAD_FAILED`
  (500), `INVALID_REQUEST` / `STATE_TRUNCATED` (422), and `REQUEST_TOO_LARGE`.
- Authentication: if `OLLAYA_API_KEY` is set, send `Authorization: Bearer
  <key>`; otherwise send no `Authorization` header.
- No auto-pull via the HTTP API.  An operator must run `ollaya pull <model>`
  while the network is available; the daemon must already be running.  The
  alternative MCP transport (`ollaya mcp`) exists but plain HTTP is simpler and
  cheaper for this use.

### `POST /api/decide` request and response shapes

Request:

```json
{
  "model": "laya:multilingual",
  "state": "User says: open the editor",
  "questions": {
    "addressed_to_agent": {
      "type": "noul",
      "instructions": "Is this addressed to the assistant?"
    }
  },
  "keep_alive": "5m"
}
```

`state` may be a string, object, or array; `keep_alive` is optional.

Question/answer schemas:

- `noul` (OpenSkydive `predicate`):
  `{"type":"noul","instructions":"..."}` (optional `criteria`) ->
  `{"type":"noul","noul":0.0..1.0}`.
- `choice`:
  `{"type":"choice","instructions":"...","criteria":["Label A","Label B"]}`
  (2-255 labels, or label->description map) ->
  `{"type":"choice","choice":"Label A","confidence":0..1,"probabilities":{...}}`.
- `score`:
  `{"type":"score","instructions":"...","criteria":[lowest,...,highest]}`
  (2-10 levels, lowest first) ->
  `{"type":"score","score":0..levels-1,"confidence":0..1,"probabilities":{...},"legend"?:...}`.
  Scores may be fractional.

## Why `laya:multilingual` primary with `decima:small` fallback

- `laya:multilingual` is the primary typed decision model: multilingual
  handling fits OpenSkydive's multilingual voice/transcript paths and its
  1024-token state window leaves more room for compact text + state context.
- `decima:small` is a smaller/lighter fallback with a 512-token state window;
  it uses the same typed `noul`/`choice`/`score` protocol, so switching is
  only a CLI/env model suffix change.  Its smaller context means callers
  should keep state especially compact.
- Neither model is pulled automatically.  The model list must be populated
  with `ollaya pull` and pulled models must be complete before live calls
  succeed.

## Integration architecture

- `openskydive/ollaya.py` defines `OllayaDecider` (`name =
  "ollaya-decider"`, `backend` property `ollaya:<model>`).
- Protocol: `async decide(questions, *, text="", images=(), state=None) ->
  list[Answer]`, matching `LocalDecider` and `OpenAICompatibleDecider`.
- Mapping:
  - `predicate` -> Ollaya `noul`; `Answer.probability` is the `noul` value.
  - `choice` -> Ollaya `choice`; `criteria` is the option label list in
    question order.  Response `probabilities` are validated and reordered to
    the question's option order in `Answer.probabilities`; `confidence` is
    stored on `Answer.confidence`.  Choice questions with fewer than 2 options
    are resolved locally (0 options -> `choice=None`, `probabilities={}`;
    1 option -> that option with probability 1.0) and are not sent to Ollaya.
  - `score` -> Ollaya `score`; default 5 levels; criteria are level
    descriptions from lowest to highest.  `risk()` questions use low->high
    risk labels for common scales; other score questions use neutral
    `N of highest` level text.  `Answer.score`, optional probabilities and
    confidence are populated.
- State: text-only -> string; state-only -> object; both -> compact JSON object
  `{"text": text, "state": state}`; neither -> `""`.  State/value is validated
  as JSON-serializable (no NaN/Infinity) and serialized compactly on the wire.
  Ollaya's own token limits/truncation still apply.
- Validation: response must be a JSON object with an `answers` object; every
  requested remote question must be present with the matching type; numbers
  must be finite; `noul` must be in `[0,1]`; choice must be one of the options
  (unique case-insensitive fallback accepted); score must be in
  `[0, levels-1]`; probabilities/confidence must be finite and in `[0,1]`.
  Malformed replies raise `MalformedDecisionError` (subclass of
  `DecisionError`) with generic messages that do not echo state, headers, API
  keys, or reply bodies.
- Transport/HTTP failures (timeouts, connection errors, HTTP error statuses)
  raise `DecisionError` with only the HTTP status and a safe Ollaya error code
  when present; no raw body/detail/state/key is included.  There are no
  automatic retries.
- Images: passing a non-empty `images=` sequence raises `DecisionError`
  ("ollaya decider is text-only; images are not supported") before any
  request.  This prevents callers from pretending the model saw a screenshot.
  `step_done()` and other screenshot-dependent questions therefore need a
  vision-capable backend or verifier, not Ollaya.
- The real HTTP call is synchronous `urllib.request` run under
  `asyncio.to_thread`; tests inject a sync or async transport callable.  The
  module never invokes `ollaya pull` or starts the daemon.
- `openskydive/decide.py` resolves `ollaya` and `ollaya:<model>` in
  `resolve_decider` and lazily exports `OllayaDecider` in `__all__`.
  `ollaya:` with an empty suffix or a model containing whitespace is rejected.
  Model tags containing `:` (for example `laya:multilingual`,
  `decima:small`) are preserved by splitting the spec only once.
- Default decider behavior is unchanged: `off` unless `--decider` or
  `OPENSKYDIVE_DECIDER` is configured.

### Voice fail-open behavior

`openskydive/cli.py` asks for `addressed_to_agent` and `intent_complete` in
one typed decision call.  With Ollaya that is one `POST /api/decide` containing
two `noul` questions.  Both probabilities must be valid and `>= 0.5` to act.
Any decider exception, malformed reply, missing answer or invalid probability
is logged as a redacted warning and fails open (the voice request is allowed);
failed/invalid checks are not cached.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENSKYDIVE_DECIDER` | `off` | Decider used when `--decider` is omitted (`ollaya`, `ollaya:<model>`, `local`, `openai-compatible[:model]`, `off`). |
| `OPENSKYDIVE_OLLAYA_MODEL` | `laya:multilingual` | Default Ollaya model when spec has no `:<model>` suffix. |
| `OPENSKYDIVE_OLLAYA_URL` | `http://127.0.0.1:11435` | Ollaya daemon base URL. |
| `OPENSKYDIVE_OLLAYA_TIMEOUT` | `3.0` | Request timeout in seconds (tight for voice; invalid/non-positive values fall back to 3.0). |
| `OLLAYA_API_KEY` | unset | Optional Bearer token; header sent only when set. |

## CLI usage and examples

```bash
# Explicit primary model (notice prints: decider: ollaya:laya:multilingual)
python -m openskydive --decider ollaya:laya:multilingual \
  --voice-stream

# Same via environment; default model is laya:multilingual
OPENSKYDIVE_DECIDER=ollaya python -m openskydive --voice-stream

# Fallback model (smaller / 512-token state window)
OPENSKYDIVE_DECIDER=ollaya:decima:small python -m openskydive --voice-stream

# Custom endpoint, timeout, or auth (only when daemon requires it)
OPENSKYDIVE_OLLAYA_URL=http://127.0.0.1:11435 \
OPENSKYDIVE_OLLAYA_TIMEOUT=2.5 \
OLLAYA_API_KEY=... \
python -m openskydive --decider ollaya
```

`--decider` help lists:
`off|local|openai-compatible[:model]|ollaya[:model]`.

Minimal manual daemon check (read-only until the model is installed):

```bash
curl -s http://127.0.0.1:11435/api/version
curl -s http://127.0.0.1:11435/api/tags
ollaya show laya:multilingual
```

## Limits

- Text-only; no screenshots/image inputs, so not a verifier for `step_done`.
- State is compact JSON but still subject to 1024 tokens (`laya:multilingual`)
  or 512 tokens (`decima:small`); the server may truncate and set
  `state_truncated`.
- One request at a time per loaded model; a busy queue or loading model can
  return HTTP 3xx/4xx/5xx error codes handled as `DecisionError`.
- Default 3-second timeout keeps voice checks from hanging; slow first loads
  should be warmed/loaded outside the tight voice loop or given a larger
  `OPENSKYDIVE_OLLAYA_TIMEOUT`.
- No auto-pull, no daemon start, no retries.

## Live verification status (2026-12-16, final verification)

- Daemon: `ollaya.service` active; `GET /api/version` ->
  `{"version":"0.12.0"}`.
- Model availability: `GET /api/tags` -> `{"models":[]}`;
  `ollaya show laya:multilingual` -> `Error: model "laya:multilingual" not
  found, try pulling it first`.  The model is **not installed**.
- Manifest/store state: `/usr/share/ollaya/.ollaya/models/manifests` is still
  empty.  The `laya:multilingual` manifest (fetched read-only with curl,
  HTTP 200, 3115 B) totals 683,339,997 B across config/ONNX/weights/tokenizer/
  decision/calibration/license/arch layers.  Present blobs include the config,
  both ONNX graphs, and small metadata layers.  The weights blob
  (`sha256:9d628fd9...-partial`) has an apparent sparse size of 643,835,514 B
  (matching the manifest) but only ~52 MB of the ~644 MB on disk; its partial
  progress file reported 52,073,754 / 643,835,514 B completed across 10 chunks,
  with 0 chunks complete.  The 34,363,188 B tokenizer blob
  (`sha256:609d8f4c...`) is completely absent.  An unrelated partial blob
  (`sha256:2bc43026...-partial`, ~55 MB on disk, sparse size 470,637,416 B)
  is also present.
- Network diagnostics (bounded, no system settings changed):
  - `ollaya.dev` resolves via DNS to Cloudflare IPv4 `104.21.93.94` /
    `172.67.208.127` and IPv6 `2606:4700:3035::ac43:d07f` /
    `2606:4700:3036::6815:5d5e`.  No HTTP(S) proxy environment variables are
    set (only `no_proxy`/`NO_PROXY`), and no local HTTP proxy is configured.
  - `GET https://ollaya.dev/api/version` timed out after 15 s from `curl -4`
    (HTTP/1.1 and HTTP/2) and `curl -6` (HTTP/1.1).
  - Manifest endpoint
    `https://ollaya.dev/v2/library/laya/manifests/multilingual`: IPv4
    HTTP/1.1 timed out at 30 s; IPv4 HTTP/2 succeeded in 6.36 s (3115 B) and
    IPv6 HTTP/1.1 succeeded in 8.37 s (3115 B).  A `curl --retry 3` run
    failed once then returned HTTP 200 in 6.92 s.  Thus the endpoint is
    intermittently reachable, but unreliable.
  - Blob throughput is severely degraded: Hugging Face range requests to the
    manifest's weights URL returned 423,829 B in 16.5 s (~26 KB/s) and
    626,905 B in 15 s (~42 KB/s); `ollaya.dev/blobs/...` returned 686,897 B in
    20 s (~34 KB/s) on IPv4 HTTP/2 and only 1,360 B in 20 s on IPv6 HTTP/2.
- Pull attempt: the earlier `ollaya pull laya:multilingual` process (pid
  188536, log `/tmp/opencode/ollaya-pull-laya.log`) has **exited/stalled and
  is no longer running**; no `ollaya pull` process is currently running.
  The log ends with `Error: download stalled:
  https://huggingface.co/.../model.safetensors` after severe network
  throttling (~20–40 KB/s).  Its weights partial file grew from ~35 MB to
  ~52 MB completed over ~5 minutes (~20 KB/s aggregate); the remaining ~590 MB
  of weights plus 34 MB tokenizer would take many hours at that throughput.
  Partial blobs were left in place; the model remains incomplete (missing
  tokenizer/manifest).  An operator can resume with `ollaya pull
  laya:multilingual` once the network recovers.
- Live `POST /api/decide`: **not verified** — the model is not installed
  (`GET /api/tags` empty), so no request was sent and no live success is
  claimed.  Once `ollaya pull laya:multilingual` succeeds and `GET /api/tags`
  lists the model, a tiny benign check can be run with state
  `"User says: open the editor"` and a `noul` question, then through
  `OllayaDecider`.
- Live `OllayaDecider`: **not verified** for the same reason (model files
  incomplete); unit tests with injected transport are the only verified
  `OllayaDecider` behavior so far.  No complete `decima:small` model is
  installed either; it remains the documented fallback choice.

## Test evidence

Fresh run:

```bash
env -u DISPLAY -u WAYLAND_DISPLAY /home/vipul/.local/share/openskydive/venv/bin/python \
  -m unittest tests.test_ollaya tests.test_decide tests.test_voice_decider tests.test_cli_controls -q
```

Result: `Ran 102 tests in 7.338s` — `OK`.

Coverage added/verified:

- `tests/test_ollaya.py` (22 tests): payload mapping for `noul`/`choice`/`score`,
  state forms/compact JSON, response parsing (ordered probabilities, choice,
  fractional score, confidence, latency/backend), local `<2` choice handling,
  malformed/missing/wrong-type/out-of-range/NaN/overflow/unlisted-choice
  replies, redacted HTTP/network/timeout errors, auth header only when key,
  text-only image rejection, environment defaults/overrides, and no pull or
  subprocess spawning.
- `tests/test_decide.py`: `resolve_decider` for `ollaya`,
  `ollaya:laya:multilingual`, `ollaya:decima:small`, env overrides, empty
  suffix and whitespace rejection, and lazy export compatibility.
- `tests/test_cli_controls.py`: help text, explicit `--decider
  ollaya:laya:multilingual`, default model notice, env
  `OPENSKYDIVE_DECIDER=ollaya:decima:small`, and `ollaya:` error handling.
- `tests/test_voice_decider.py`: Ollaya fake-transport dual-predicate
  (`addressed_to_agent` + `intent_complete`) voice check, both `>= 0.5`
  accepted and low `intent_complete` rejected.
