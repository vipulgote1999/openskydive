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

### Endpoint URL policy (local loopback only, no remote opt-in)

`OllayaDecider` is a local-daemon client: the base URL
(`OPENSKYDIVE_OLLAYA_URL`, default `http://127.0.0.1:11435`) must use an
explicit `http://` or `https://` scheme, resolve exclusively to loopback
(`localhost`, `127.0.0.0/8`, or `::1`), have a valid port when specified,
and carry no userinfo credentials (`user:pass@host`). Remote/LAN hosts and
credentialed URLs are rejected before `urllib` opens a connection; there is
no remote-endpoint opt-in. Transport-injected `decide()` tests continue to
work because the policy is enforced in the real HTTP `_post` path.

Policy rejections raise `DecisionError` with a fixed, generic message that
never echoes the raw URL, API key, state, query tokens, or response bodies.
HTTP/network errors keep the existing status/safe-code-only redaction, so
key/state/URL credentials cannot leak through error text.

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

Minimal manual daemon check (read-only):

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

## Live verification status (2026-12-16 17:36 UTC, verified live)

- Daemon: `ollaya.service` active; `GET /api/version` at 17:36:14Z ->
  `{"version":"0.12.0"}`.
- Model availability: `GET /api/tags` lists both models; manifests are present
  under `/usr/share/ollaya/.ollaya/models/manifests/ollaya.dev/library/`:
  - `laya:multilingual`: 322M params, ONNX, F16/F32, size 683,340,362 B,
    digest `2840506e1f978aeb696a6f84af43ecc7fca95754cb63a67bafe6132532d384eb`;
    manifest `laya/multilingual` (3115 B).  `ollaya show laya:multilingual`
    succeeded and reports context length 1024, multilingual, capabilities
    `choice`, `score`, `noul`, `act`.
  - `decima:small`: 122M params, ONNX, F32, size 510,021,184 B, digest
    `ae8ba9b80ee181b6c10f8199870e5fca984f187d8ffa7880ab9cb728957a93a3`;
    manifest `decima/small` (2758 B).
- Pull/process state: no `ollaya pull` process remains; the
  `laya:multilingual` pull completed with sha256 digest verification and
  manifest written (the earlier stalled-attempt log under
  `/tmp/opencode/ollaya-pull-laya.log` is stale).  The network pull took a
  long time with intermittent throttling; that is the main remaining
  operational caveat, not an availability issue.
- Live `POST /api/decide`, state `"User says: open the editor"`, question
  `{"open_app":{"type":"noul","instructions":"Is the user asking to open an
  app?"}}`:
  - `laya:multilingual`: cold HTTP 200, `noul=0.9773`,
    `input_tokens=41`, `state_truncated=false`, `total_duration=1.7017s`
    (`load_duration=1.6860s`, `eval_duration=0.0156s`); warm HTTP 200,
    `noul=0.9773`, `total_duration=5.405ms` (curl total 0.0058s).
  - `decima:small`: cold HTTP 200, `noul=0.7467`, `input_tokens=48`,
    `state_truncated=false`, `total_duration=1.0392s`
    (`load_duration=1.0339s`, `eval_duration=0.0053s`); warm HTTP 200,
    `noul=0.7467`, `total_duration=6.085ms` (curl total 0.0066s).
- Live typed `choice` + `score` on the same state (warm):
  - `laya:multilingual`: choice `app` -> `"editor"` with
    `confidence=0.943`, `probabilities={"editor":0.962,"browser":0.0176,"terminal":0.0204}`;
    score `specificity` -> `2.4419` with `confidence=0.151` and 5-level
    probabilities/legend; total 10.8ms.
  - `decima:small`: choice `app` -> `"editor"` with
    `confidence=0.9916`, `probabilities={"editor":0.9944,"browser":0.0014,"terminal":0.0042}`;
    score `specificity` -> `1.6113` with `confidence=0.4041` and 5-level
    probabilities/legend; total 9.0ms.
- Live `OllayaDecider` via `/home/vipul/.local/share/openskydive/venv/bin/python`
  at 17:36:32Z on `text="open the editor"` with
  `[addressed_to_agent(), intent_complete()]` (warm daemon):
  - `model="laya:multilingual"` (`backend="ollaya:laya:multilingual"`):
    `addressed_to_agent=0.0248`, `intent_complete=0.0815`,
    `latency_ms=15.674`.
  - `model="decima:small"` (`backend="ollaya:decima:small"`):
    `addressed_to_agent=0.5278`, `intent_complete=0.5118`,
    `latency_ms=13.062`.
  No errors or redaction leaks; only parsed probabilities/backend/latency were
  emitted.  Note these raw model probabilities are not calibrated voice
  thresholds yet; the voice gate's `>= 0.5` cutoff should be validated on real
  transcripts before relying on either model.
- Remaining caveats: models are text-only (no screenshot/vision, not a
  `step_done` verifier); context limits are 1024 tokens (`laya:multilingual`)
  and 512 tokens (`decima:small`), with server-side truncation reported via
  `state_truncated`; thresholds are uncalibrated; initial model load takes
  ~1.0–1.7 s while warm calls are ~6–16 ms; the network pull was slow and
  flaky.

## Test evidence

Fresh Ollaya-only run (2026-12-16 17:36 UTC):

```bash
env -u DISPLAY -u WAYLAND_DISPLAY /home/vipul/.local/share/openskydive/venv/bin/python \
  -m unittest tests.test_ollaya -q
```

Result: `Ran 22 tests in 5.030s` — `OK`.

Earlier broader suite run:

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
