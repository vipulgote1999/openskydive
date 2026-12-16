# Freefall open pull requests — triage for OpenSkydive (2026-12-16)

## Scope and method

- **Source:** 839 open PRs on `walidboulanouar/freefall` as of 2026-12-16
  (`/tmp/opencode/freefall-open-prs.txt`, from authenticated `gh api --paginate`;
  `/tmp/opencode/freefall-open-prs.json` has the first 100 detailed entries).
- **Method:** title triaged all 839 entries, excluding obvious platform-only
  (macOS/Swift app, Windows UI Automation/MSI, Rust-only clients), docs/l10n,
  packaging/CI, and MCP-only work. Fetched metadata (`gh pr view`) for 56
  candidate PRs and read 39 diffs (`gh pr diff`, 15–20 s timeout each; #417
  diff was unavailable, so its note relies on its body). No binaries were
  downloaded and no Freefall code was executed.
- **Comparison target:** this OpenSkydive tree as inspected on disk:
  `openskydive/{instant,decide,ollaya,verify,hex_stt,safety,session,voice,gui_voice,providers,frames,replay,redact,cli,webui,input_backends}.py`
  and `tests/`. The triage was later updated with status for PRs actually
  implemented in the current worktree.
- **Scope note — MCP:** Freefall's MCP server is intentionally deferred/ignored
  in OpenSkydive (not ported). Separately, Ghidra MCP was used only as an
  external reverse-engineering tool for `docs/GHIDRA-FREEFALL.md`; that is not
  an OpenSkydive MCP-server feature.
- **Other workstreams (not PR ports):** the speed optimization pass
  (`docs/SPEED-OPTIMIZATION.md`), local Hex STT (`docs/LOCAL-STT.md`), completion
  verification (`openskydive/verify.py`), Ollaya typed decision backend
  (`docs/OLLAYA.md`), and static Ghidra Freefall binary analysis
  (`docs/GHIDRA-FREEFALL.md`) were separate additions, not ports from this PR
  list. Live Ollaya `POST /api/decide` remains unverified pending model download/
  network blocker (see `docs/OLLAYA.md`).
- **Clean-room:** Freefall and OpenSkydive are both MIT; this document records
  ideas/behaviours to adapt, not code to copy.

## Summary

- **Title triage (approximate):** ~240 titles are dominated by macOS app/Swift
  or Windows-only work; ~34 are docs/l10n/release notes; ~16 are MCP-only;
  ~50 are tests/CI/packaging/client-runner; the remainder are core brain,
  safety, voice/STT, instant-command, provider, capture/UI candidates.
- **Deep inspection:** 56 metadata records and 39 diffs. Merge metadata (from
  the 56 JSON records): most are `MERGEABLE/BLOCKED` (awaiting review/checks);
  eleven are `CONFLICTING/DIRTY` (#253, #270, #280, #319, #417, #430, #442,
  #496, #764, #767, #809); this status is a snapshot and may move.
- **Already implemented in OpenSkydive (from earlier Freefall-inspired work):**
  instant commands subset (`instant.py`), drive/dry-run/guide modes, fast
  `decide.py` layer, secret redaction (`redact.py`), web approval card with
  countdown, repeat loop backstop, no-retention defaults, `--events-json`
  replay, web flight-deck UI.
- **Ported/covered from this triage (now Done):** instant parser PRs
  #1101/#719/#1170/#1161/#642/#280; safety deny rules #1040/#430/#417/#1041;
  decider risk hardening #981/#629/#695; replay validation/instant replay
  #218/#764/#493; voice decision cache/dual predicates #1181;
  malformed-decision subclass #1062 and Claude temperature omission #872.
- **Still deferred/future:** prompt-hygiene sanitizer #1044 (not implemented),
  long-session compaction #1173, retryable fallback classification #809,
  screen-data extraction #442, “undo that” instant command #270, repeated-stop
  utterance handling #1023, plus design/audit items (#1186/#1054/#819/#401/#987
  etc.). Large Freefall brain features (Live mode, MCP, routines, tasks/app
  notes, AX element tables, Telegram-style queues) remain out of scope; MCP
  server support is intentionally deferred/ignored.

## Prioritized candidates

Legend: **P0** high impact/low risk, **P1** useful/medium, **P2** optional or
needs design. “Covered?” = already present in OpenSkydive today.

| PR | Title | Category | What it changes | OpenSkydive applicability | Covered? | Action |
|----|-------|----------|-----------------|---------------------------|----------|--------|
| #1101 | fix(instant): match curly single quotes in `_quoted` via quote pairs | Instant | `_quoted` accepts `‘…’` and paired quote map | **Direct:** `instant.py:_quoted` misses `‘…’` | **Covered/Done:** `_QUOTE_PAIRS` + tests | Landed (tests only) |
| #719 | fix(instant): split the verb on any whitespace | Instant | Split verb on `\s+`, not literal space | **Direct:** `type`/`press` use literal space/tab; NBSP fails | **Covered/Done:** verb split on any whitespace + tests | Landed (tests only) |
| #1161 | fix(instant): hand press chords to `parse_combo` verbatim when `+` is present | Instant | Preserve literal `+` (`press cmd++`) | **Direct:** `_parse_chord` splits on `+` and drops `+` | **Covered/Done:** literal `+` chord parsing + tests | Landed (tests only) |
| #1170 | fix(instant): match shortcut phrases in decomposed Unicode | Instant/STT | NFC-normalize input before matching | **Direct hygiene:** `instant.match` does no NFC; useful for dictation/accented app names | **Covered/Done:** NFC normalize in `match` + tests | Landed (tests only) |
| #642 | Linux: support `rightctrl`, `rightalt`, `rightwin` aliases | Input/keys | Add right-modifier names | **Direct:** `instant._MODIFIERS` and `input_backends._KEY_ALIASES` lack them | **Covered:** right-modifier aliases in instant normalization + tests | Landed (tests only) |
| #280 | Preserve Backspace and punctuation in instant key commands | Instant/keys | Named punctuation (`plus`, `comma`, `backtick`) and unambiguous Backspace | **Direct-ish:** `_KEY_TOKEN` rejects backtick/`+`; Linux has no OS ambiguity | **Covered/Done:** named punctuation/Backspace/`bksp` + literal `+` tests | Landed (tests only) |
| #1186 | fix(commands): reject a second command after press/hold/inspect/copy | Brain parser | Reject trailing command word on same line | **Concept:** no `commands.py`/line parser here; `instant._parse_chord` can turn trailing words into keys | **Partial:** unknown-word key rejection makes prose fall through to planner; no line parser | Future/adapt (P1; not a line parser) |
| #1054 | fix(commands): reject a second command written on same line | Brain parser | Same family as #1186 | Same as #1186 | **Partial:** same unknown-word fallback; no commands parser | P1 if commands parser added |
| #1040 | fix(safety): deny downloaded scripts after shell list separators | Safety | Extend `curl|sh` deny to `&&`, `;` | **Direct:** `safety.py:_BLOCK_PATTERNS` only covers plain pipe | **Covered/Done:** remote-script segment/substitution deny logic + tests | Landed |
| #430 | Deny downloaded scripts via `$(...)`, `<(...)` or later pipe | Safety | Shell/eval/source wrappers and teeing | **Direct:** same gap in `_BLOCK_PATTERNS` | **Covered/Done:** wrappers/substitutions/teeing denied + tests | Landed |
| #417 | Deny forced recursive `rm` however flags are written | Safety | `rm -r -f`, `--recursive --force`, flags after path | **Direct:** current regex only `rm -rf`/`-fr` | **Covered/Done:** forced recursive `rm` argument parser + tests | Landed |
| #1041 | fix(gate): deny backslash-newline continuations | Safety | Join shell continuations before deny check | **Direct concept:** add continuation normalization to typed shell checks in `safety.py` | **Covered/Done:** flattened continuation forms blocked + tests | Landed |
| #981 | Offline risk check: 7 more languages | Decide/safety | Adds IT/NL/PL/TR/UK/ID/VI risk words | **Direct:** `decide.py RISKY_I18N` only ES/FR/DE | **Covered/Done:** multilingual risk vocab + safe counterexample tests | Landed |
| #629 | decide: drop every format character before matching risk word | Decide | Normalize format/zero-width chars | **Applicable:** `LocalDecider` regex can be evaded; normalize input | **Covered/Done:** drops `Cf`, accent-stripped reading + tests | Landed |
| #695 | Offline risk check: underscore/hyphen joined words | Decide | Catch `send_button`, `Sign-in` | **Applicable:** `decide.py RISKY` uses `\b` only | **Covered/Done:** underscore/hyphen-joined matching + tests | Landed |
| #1062 | decide: malformed reply must not fall back to offline check | Decide/safety | Malformed decision fails closed (ask) | **Concept:** `decide.py` raises `DecisionError` for both malformed and transport and CLI fails open for addressing | **Covered/Done:** `MalformedDecisionError` subclass added; safety fail-closed remains future when decider is wired into SafetyGuard | Landed (subclass) |
| #1181 | Reuse voice decisions and opt-in early scrolling on stable speech | Voice/decider | Memoize repeated partial decisions; validate both predicates | **Partial:** `cli._addressed_to_agent` re-asks per partial; early partial action already stronger (`--voice-stream` lookahead) | **Covered/Done:** both predicates in one call, validated, per-stream cache, failures not cached + tests | Landed |
| #1023 | Voice: repeated “stop” utterances still stop | Voice/STT | Phrase segmentation accepts repeated stop words | **Applicable if** stop-word handling lands; current CLI uses `/stop`/Esc | No | Deferred/future P2 (feature) |
| #218 | Report malformed replay events with line numbers | Replay/errors | Validate records, line-numbered decode errors | **Direct:** `replay.load_records` blindly `json.loads` each line | **Covered/Done:** `ReplayError` path/line, type/non-finite validation + tests | Landed |
| #764 | Include instant commands in session replays | Telemetry/replay | Log instant timings/outcome | **Partial:** events JSON records `instant` + instruction; replay re-matches, but no dedicated test/telemetry kind | **Covered/Done:** instant record replay + sequential `again` state tests | Landed (tests) |
| #567 | Use configured run history when replay has no path | Replay DX | Fallback to configured runs dir | N/A (no runs-dir config in CLI) | No | Skip unless storage added |
| #493 | Handle missing/inaccessible logs when replaying a directory | Replay/errors | Graceful path errors | Partially relevant if replay gains directories | **Covered/Done:** clear missing/permission/directory/read errors + script exit 2 (no directory recursion) | Landed (diagnostics) |
| #1126 | Don't treat screen change that forced replan as animation | Planner loop | Only cache animation box after successful verdict | N/A (different loop/decider architecture) | No | Skip |
| #1064 | Stop retrying screenshot when provider returns no stream data | Providers | Detect HTML/empty SSE response | **Mostly N/A:** our provider is non-streaming; JSON parse already raises `ProviderError` | Partial | Skip |
| #1165 | Stop text planner on empty reply | Providers/loop | Empty stream ends task without re-upload | **Covered for per-step:** empty actions → `planner-done`; `plan_task` retries once by design | Covered | No change / document behavior |
| #872 | Omit temperature for Claude in `openai_compatible` | Providers | Skip rejected `temperature` param | **Provider already omits temperature;** decider payload hardcodes `temperature: 0` | **Covered/Done:** decider `_sends_temperature` omits for Claude/Anthropic + tests | Landed (decider guard) |
| #809 | Fall back to second model on retryable failures | Providers | Fallback chain on 429/5xx pre-token | **Partial:** `FallbackProvider` tries all providers on any exception; no retryable classification | Partial | Deferred/future P2 (classify retryable errors) |
| #1173 | Compact older turns for long tasks | Session/context | Token estimate + summarize old turns | **Applicable:** `session.conversation`/`history` unbounded; provider only sends last 10 history entries; no compaction | No | Deferred/future P1/P2 (long-session memory) |
| #1172 | Point and ask on low-confidence targets | Decide/grounding | Confidence threshold pauses/asks | **Not directly portable:** `decide.target()` exists but no confidence metadata/UI flow | No | P2/research |
| #1044 | Strip prompt structure from untrusted context fields | Provider prompt safety | Sanitize newlines/fences/role tags in task/notes/feedback | **Applicable:** `providers.py` inserts instruction/window titles into messages; no sanitizer | No (**not implemented**) | Deferred/future P1 (prompt-injection hygiene) |
| #442 | Copy screen data as CSV/JSON/Markdown | Feature/data | New `data` answer + validation/copy/save | **New feature:** needs new action kind/clipboard/UI surface; sizeable | No | Deferred/future P2 optional |
| #270 | “undo that” instant command | Feature/instant | Undo shortcut with journal/refuse-send rules | **Partial idea:** simple ctrl+z shortcut easy; full journal semantics need new state | No | Deferred/future P2 (shortcut first) |
| #923 | open bare domain spoken with sentence punctuation | Instant/open | Strip trailing `.`/`!` for unquoted domain | **N/A now:** instant explicitly rejects URLs (`open https://example.com` → None) | No | Skip until open-URL support |
| #1085 | Recognise Tor/Mullvad Browser as browsers | Instant | Extend browser name list | **N/A now:** OpenSkydive instant has no browser-only phrase/`is_browser` gate | No | Skip |
| #1183 | Stop dispatch on frame holds and await recovery frames | Session/privacy | Hold generation, no stale-frame dispatch | **N/A:** OpenSkydive has no `frames_held`/private-frame hold state | No | Skip |
| #1176 | Keep task ids unique across brain process restarts | Server/state | Persisted id counter | **N/A:** no brain task server/ids | No | Skip |
| #936 / #823 | Repeat-guard stuck reporting / mouse stroke start point | Planner loop | Skip repeated actions and report stuck | **Mostly covered:** `session.py` repeat backstop stops with `repeat-limit`; no line `done` or mouse-stroke actions | Partial | Skip (different action model) |
| #819 | Clear planner history when session changes mode | Session/state | Clear history on mode change | **Applicable concept:** `AgentSession.set_mode` keeps `conversation`/`history`; careful with existing tests | No | P2 design decision |
| #1037 / #615 | Refuse non-loopback `serve --host` unless opt-in | Security/server | Loopback check + `--allow-remote` | **Already safe by default:** web UI hardcodes `host="127.0.0.1"` and CLI exposes no host flag | Covered | Add guard if `--host` is ever exposed |
| #767 / #1089 | Config errors for invalid numeric/bool env vars | Config/errors | Typed coercion errors naming env var | **Partial:** env parsing exists in `cli.py`/`providers.py` but ad hoc; not central config file | Partial | P2 central env validation |
| #1091 | Refuse reversed pointer guard box | Input/config | Validate `x0<=x1, y0<=y1` | **N/A:** no pointer guard-box option | No | Skip |
| #1123 | clients: `--help` stdout exit 0 | CLI/client | Fix Rust client arg parsing | **N/A:** Python argparse already exits 0 to stdout | Covered | Skip |
| #401 | Skip failed grab, stop after 20 in a row | Capture client | Tolerate transient capture errors | **Applicable idea:** `FrameProducer.run` behavior on repeated grab errors should be checked; `session` currently waits on frame timeout | Partial | P2 (capture resilience) |
| #987 | Capture shutdown safe inside callbacks/restarts | Capture lifecycle | Stop/join/restart safety | **Partial:** `FrameProducer.stop/join` already had a fix (`_stop_event`); review callback/restart races | Partial | P2 audit |
| #204 / #317 / #319 / #496 | Live pump/frame retry/seq/stop frame edge cases | Capture/live | Various frame lifecycle fixes | **N/A/partial:** no Live pump; `LatestFrameBuffer`/producer seq resets per instruction | No | Skip unless parity work resumes |
| #1091+others (UI) | macOS/Windows app and l10n PRs | Platform | UI-only | **N/A** on Linux/stdlib | — | Skip |

## Detailed notes for top candidates

### 1. Instant command parser hardening — #1101, #719, #1161, #1170, #642, #280 — **Covered/Done**

**Status:** landed in `openskydive/instant.py` (plus literal `+` wtype argv
handling) with regression tests in `tests/test_instant.py`
(`test_parser_pr_fixes`, `test_wtype_key_argv_literal_plus`). #1186/#1054's
unknown-word key fallback is partially covered; there is still no line parser.

Original notes (now historical) — all map to `openskydive/instant.py`:

- **#1101 (`_quoted`, `instant.py:127`):** currently only recognizes straight
  `"`/`'` and curly double `“…”` (with an awkward same-char check). Replace
  with a closing-delimiter map `{'\"': '\"', \"'\": \"'\", '“': '”', '‘': '’'}`
  and add tests for `type ‘hello’` and `type “hello”`. Keep STT curly quotes
  in `match` normalization (`s.replace("’", "'")` already partially does this).
- **#719 (`match`, `instant.py:168`):** `type`/`press` checks use
  `startswith("type ")`/`"type\t"` and `startswith("press ")`/`"press\t"`;
  preserve NBSP/other Unicode spaces by matching with a regex (`^verb\s+`)
  or `split(None, 1)` after validating leading verb. `scroll`/`open`/`page`
  regexes already use `\s+`. Add tests for `press\tcmd+t`, `press\u00a0cmd+t`,
  `type\thello`, `type\u00a0hello`, `open\tCalculator`.
- **#1161 (`_parse_chord`, `instant.py:149`):** `chord.replace("+", " ").split()`
  loses a literal `+` (`press ctrl++` becomes `ctrl`). Preserve `+`-separated
  tokens: if chord contains `+`, parse tokens around `+` while treating a
  trailing `++` as a literal `+` key (and allow `+` in `_KEY_TOKEN`). Note
  #280 also adds named punctuation (`plus`, `comma`, `backtick`); add
  canonicalization in `_normalize_key`/`_KEY_NAMES` and ensure
  `input_backends._normalize_key` maps `+` to the right keysym (`plus` for
  xdotool and `wlvirtual` shifted `=`).
- **#1170 (`match`):** call `unicodedata.normalize("NFC", s)` once after
  trimming/normalizing whitespace and before `low = s.lower()`. This also
  makes future non-English instant phrases safe for NFD dictation.
- **#642:** add `rightctrl`→`ctrl`, `rightalt`→`alt`, `rightwin`→`super` to
  `instant._MODIFIERS` (or distinct canonical keys) and to
  `input_backends._KEY_ALIASES` / `wlvirtual._MODIFIERS` as appropriate.
- **#1186/#1054 influence:** instant does not use Freefall's line parser, but
  `_normalize_key` currently accepts any alphanumeric word as a key, so
  `press return click 10 20` can be read as a five-key chord. Restrict valid
  key tokens (or reject command-verb words/trailing numeric coordinates) so
  multi-command prose falls through to the planner. This is a useful local
  adaptation of #1186.

### 2. Safety-gate typed shell deny rules — #1040, #430, #417, #1041 — **Covered/Done**

**Status:** landed in `openskydive/safety.py` with denied/allowed coverage in
`tests/test_safety.py` (`test_remote_script_execution_blocked`,
`test_forced_recursive_rm_blocked`, `test_backslash_newline_continuations_blocked`).

Original notes (now historical): `safety.py` now blocks `curl…|sh`,
`wget…|sh`, remote scripts after shell separators/substitutions/wrappers/teeing,
forced recursive `rm` flag spellings/orderings, and backslash-newline
continuations; existing deny-only behavior is preserved:

- **Remote script execution (#1040, #430):** deny `curl`/`wget` followed by
  `|`, `&&`, `;`, process substitution `<( )` / `>=( )`, or wrapped in
  `sh/bash/zsh -c "$(curl …)"`, `eval "$(wget …)"`, `source <(curl …)`, or
  `curl … | tee f | sh`. Keep exceptions: `curl … | shasum`, `| jq`,
  `echo "$(curl …)"`.
- **Forced recursive delete (#417):** deny `rm` with both a recursive flag
  (`-r`, `-R`, cluster `-vr`, `--recursive`) and a force flag (`-f`,
  `--force`) in any order, including after the path and quoted `"rm"`;
  do not deny single-flag `rm -r old`, `rm -f notes.txt`, or prose like
  `confirm -rf`.
- **Backslash-newline continuations (#1041):** before testing deny patterns,
  also test a copy with `\\\n`/`\\\r\n` removed (and shell-joined lines) so
  `r\<newline>m -rf /` and `su\<newline>do ls` are caught. Apply only to
  `type`/`key` text (this is where typed shell commands occur in
  OpenSkydive).
- These are deny-only changes (no new confirmation friction); add tests to
  `tests/test_safety.py` for both denied and allowed pairs.

### 3. Offline multilingual risk vocabulary — #981, #629, #695 — **Covered/Done**

**Status:** landed in `openskydive/decide.py` (`RISKY`/`RISKY_I18N`,
`_normalize_risk_text`, `_risk_readings`, `_MARKED_SAFE`) with tests in
`tests/test_decide.py` (more languages, safe counterexamples, format
characters, underscore/hyphen-joined words). `SafetyGuard` still does not call
the decider for risk; this hardens the decider layer/future safety wiring.

Original notes (now historical): `decide.py:LocalDecider` gained risk
vocabulary for English, Spanish, French, German plus the PR's extra
verb/phrase lists (Italian, Dutch, Polish, Turkish, Ukrainian, Indonesian,
Vietnamese) with “verbs/phrases only” caution. Also added:
- accent/mark stripping and `_MARKED_SAFE` exceptions (`pagó`, `pagò`, `mùa`,
  `múa`, `mưa`) before regex matching;
- removal of Unicode format characters (`Cf`) and matching over
  underscore/hyphen-joined tokens for #629/#695.

Tests belong in `tests/test_decide.py` alongside existing risk examples. Note
that `SafetyGuard` does not yet call the decider for risk; this improves the
decider layer and future safety wiring, but is not a by itself a new runtime
guard for typed actions.

### 4. Replay validation and instant replay coverage — #218, #764, #493 — **Covered/Done** (#567 skipped)

**Status:** landed in `openskydive/replay.py` and `scripts/replay_events.py`
with tests in `tests/test_replay.py` (`test_malformed_json_reports_path_and_line`,
invalid field types, truncated trailing behavior, missing/inaccessible/directory
path diagnostics, instant replay + sequential `again`, script exit codes).
Compatibility with old/new records is preserved (unknown kinds/omitted fields
accepted; non-finite `ts`/`action_args` rejected; `ReplayError` has path/line/
prior_records/trailing). #567 (configured runs-dir fallback) was skipped —
OpenSkydive has no runs-dir CLI config. #493 is covered as explicit path-error
diagnostics (no directory recursion).

### 5. Voice decision reuse and validation — #1181 — **Covered/Done**

**Status:** landed in `openskydive/cli.py` (`_addressed_to_agent`) and
`openskydive/decide.py` (`intent_complete`): one call asks both
`addressed_to_agent` + `intent_complete`, validates probabilities, requires
both >= 0.5, memoizes a successful complete verdict per exact partial text
within a stream (`cache` passed per stream), never caches failures, and fails
open with redacted warnings. Tests in `tests/test_voice_decider.py`
(dual predicates, threshold/valid low, duplicates/missing/invalid fail-open
without caching, cache reuse/changed text, exception warning, per-stream cache
scope, Ollaya fake transport). The opt-in early-action behavior remains
`--voice-stream` lookahead; no narrower `--early-scroll` mode was added.

### 6. Provider / prompt robustness — #1062/#872 **Covered/Done**; #1044/#809 **deferred/future**

- **#1044 (not implemented; deferred/future):** `providers.OpenAICompatibleProvider.plan/plan_task/plan_stream`
  put the raw instruction, window titles (`_windows_context`), done hints and
  history into request messages. A sanitizer (collapse newlines, strip prompt
  markers/fences/role tags, cap length) for untrusted text fields is still not
  implemented; keep structured JSON action feedback intact when added. Tests
  would go in `tests/test_providers.py`.
- **#1062 (Covered/Done — subclass):** `MalformedDecisionError` now subclasses
  `DecisionError` and is raised for malformed/missing/wrong-type/non-finite
  answer payloads with generic redacted messages; transport failures remain
  `DecisionError`. Callers can distinguish malformed replies; `--voice-stream`
  addressing keeps intentional fail-open with warning. Using the decider
  fail-closed in SafetyGuard remains future work.
- **#1165/#1064:** provider is non-streaming (`urllib` JSON), so HTML/empty
  stream handling is not applicable; JSON decode errors already become
  `ProviderError`. Empty per-step plan already stops (`planner-done`);
  `plan_task` intentionally retries once with a nudge — keep that behavior
  and document it rather than porting #1165 blindly.
- **#872 (Covered/Done):** `OpenAICompatibleProvider._call_messages` sends no
  `temperature`; the decider now applies `_sends_temperature(model)` and omits
  `temperature` for Claude/Anthropic model names while keeping `temperature=0`
  for others, covered by `tests/test_decide.py`.
- **#809 (deferred/future; not implemented):** `FallbackProvider` already
  catches any provider exception and tries the next provider, collecting
  errors. Consider adding a `retryable` marker on `ProviderError` (HTTP 429/5xx
  versus auth/parse errors) and logging switches, but avoid retrying after
  partial execution (single-shot plan API makes pre-dispatch fallback
  straightforward).

### 7. Session memory / mode hygiene — #1173, #819, #1023, #401, #987

- **#1173:** `session.conversation` and `session.history` grow without bound
  in long-lived GUI sessions; providers only send `_history_messages` last 10
  and `_done_context` last 10, and `seen = conversation + history`. A small
  compaction/truncation policy (keep recent turns, summarize old actions,
  redact text, configurable threshold) would bound memory/context for long
  sessions. Larger than the P0 parser/safety patches; stage after those.
- **#819:** `AgentSession.set_mode` updates `config.mode` and provider mode
  hint but leaves `conversation`/`history` intact. If mode switches should
  not mix guide/drive context, clear conversation (or tag mode in entries).
  Check `tests/test_modes.py` expectations first; existing tests switch modes
  on sessions with history.
- **#1023:** OpenSkydive has no built-in multilingual stop-word classifier;
  CLI uses `/stop`, Esc-Esc, overlay Stop, and `session.stop()`. Porting #1023
  only makes sense if adding voice stop words to `voice.py`.
- **#401/#987:** `FrameProducer.run` and `LatestFrameBuffer` are simpler than
  Freefall's client; review repeated `grab()` exceptions (producer error
  state) and restart/stop races as a small audit, not a direct port.

## Remaining implementation backlog (future)

The earlier P0/P1 batch items (instant parser, safety deny rules, decider risk
hardening, replay validation, voice decision cache/validation, #1062/#872
robustness) have landed and are marked **Covered/Done** above; remove them from
future batches. Remaining deferred candidates:

1. **Provider prompt hygiene (P1, not implemented):** #1044 sanitizer in
   `openskydive/providers.py`; then consider #1173 compaction if long-session
   use grows.
2. **Retryable provider fallback (P2):** #809 retry classification on
   `FallbackProvider`/`ProviderError`.
3. **Long-session memory (P1/P2):** #1173 conversation/history compaction.
4. **Design/feature candidates:** #1186/#1054 line-parser guard (no commands
   parser yet), #819 clear planner history on mode change, #1023 multilingual
   voice stop words, #401/#987 capture/restart race audit, #442 screen-data
   extraction, #270 “undo that” with journal semantics.

**Useful PR numbers to watch/port later:** #1173, #1044, #809, and the feature
pair #442 (screen-data extraction) / #270 (undo); #1186/#1054 only if a line
parser is added.

**Non-PR workstreams (separate from this triage):** `docs/SPEED-OPTIMIZATION.md`
(speed pass), `docs/LOCAL-STT.md` (local Hex STT), `openskydive/verify.py`
(completion verification), `docs/OLLAYA.md` (typed Ollaya backend; live model
still pending download/blocked by network failure), and
`docs/GHIDRA-FREEFALL.md` (static binary analysis using Ghidra MCP as an
external RE tool; OpenSkydive MCP-server support remains intentionally
deferred/ignored).
