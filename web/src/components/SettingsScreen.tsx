import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import type { SafeSettings, SessionState, SettingsPayload } from "../types";
import {
  getSettings,
  postDexterTest,
  postModels,
  postSettings,
} from "../api";
import { XIcon } from "../icons";

interface Props {
  state: SessionState;
  onClose: () => void;
  onApplied: (state: SessionState) => void;
}

const DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1";
const DEFAULT_MODEL = "deepseek-v4.1-flash";
const DEFAULT_MODEL_LABEL = "DeepSeek V4.1 Flash 1214";
const DEFAULT_DEXTER_URL = "ws://127.0.0.1:8765/ws";

const BACKENDS = ["auto", "planned", "hybrid", "openai-compatible", "dexter", "mock"];
const REASONING_EFFORTS = ["none", "minimal", "low", "medium", "high", "max"];
const STT_BACKENDS = ["auto", "hex", "whisper"];
const VERIFIERS = ["off", "heuristic", "openai-compatible", "ollaya"];
const DECIDERS = ["off", "local", "openai-compatible", "ollaya"];

const BACKEND_LABELS: Record<string, string> = {
  auto: "Auto (recommended)",
  planned: "Planned (LLM plans, Dexter grounds)",
  hybrid: "Hybrid (Dexter-first, LLM backup)",
  "openai-compatible": "OpenAI-compatible LLM only",
  dexter: "Dexter only (desktop grounding)",
  mock: "Mock planner (offline demo only)",
};

const VERIFIER_LABELS: Record<string, string> = {
  off: "Off",
  heuristic: "Heuristic (offline)",
  "openai-compatible": "OpenAI-compatible (screenshots)",
  ollaya: "Ollaya vision d1:3b-vision (local, fast)",
};

const DECIDER_LABELS: Record<string, string> = {
  off: "Off",
  local: "Local heuristic",
  "openai-compatible": "OpenAI-compatible",
  ollaya: "Ollaya local daemon",
};

function modelLabel(id: string, metadata: Record<string, { label?: string; note?: string }>): string {
  const meta = metadata[id];
  if (meta?.label) {
    return meta.label === id ? id : `${meta.label} (${id})`;
  }
  return id;
}

export function SettingsScreen({ state, onClose, onApplied }: Props) {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [settings, setSettings] = useState<SafeSettings | null>(null);

  const [backend, setBackend] = useState("auto");
  const [preset, setPreset] = useState("opencode-go");
  const [baseUrl, setBaseUrl] = useState(DEFAULT_BASE_URL);
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [model, setModel] = useState(DEFAULT_MODEL);
  const [reasoningEffort, setReasoningEffort] = useState("none");
  const [stream, setStream] = useState(true);
  const [dexterUrl, setDexterUrl] = useState(DEFAULT_DEXTER_URL);
  const [verifier, setVerifier] = useState("off");
  const [verifierModel, setVerifierModel] = useState("");
  const [decider, setDecider] = useState("off");
  const [deciderModel, setDeciderModel] = useState("");
  const [stt, setStt] = useState("auto");
  const [allowMock, setAllowMock] = useState(false);

  const [models, setModels] = useState<string[]>([]);
  const [metadata, setMetadata] = useState<Record<string, { label?: string; vision?: boolean; note?: string }>>({});
  const [fetchingModels, setFetchingModels] = useState(false);
  const [modelStatus, setModelStatus] = useState("");
  const [dexterStatus, setDexterStatus] = useState("");
  const [testingDexter, setTestingDexter] = useState(false);

  const panelRef = useRef<HTMLDivElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const baseId = useId();
  const titleId = `${baseId}-title`;

  const applySettingsToForm = useCallback((data: SafeSettings) => {
    setSettings(data);
    setBackend(data.backend || "auto");
    setPreset(data.provider_preset || "opencode-go");
    setBaseUrl(data.base_url || data.opencodeGoBaseUrl || DEFAULT_BASE_URL);
    setModel(data.model || data.defaultModel || DEFAULT_MODEL);
    setReasoningEffort(data.reasoning_effort || "none");
    setStream(data.stream !== false);
    setDexterUrl(data.dexter_url || DEFAULT_DEXTER_URL);
    const rawVerifier = String(data.verifier || "off").trim();
    const lowerVerifier = rawVerifier.toLowerCase();
    let baseVerifier = rawVerifier;
    let modelFromSpec = "";
    if (lowerVerifier.startsWith("ollaya:")) {
      baseVerifier = "ollaya";
      modelFromSpec = rawVerifier.slice("ollaya:".length).trim();
    } else if (lowerVerifier.startsWith("openai-compatible:")) {
      baseVerifier = "openai-compatible";
      modelFromSpec = rawVerifier.slice("openai-compatible:".length).trim();
    }
    setVerifier(baseVerifier || "off");
    setVerifierModel(data.verifier_model || modelFromSpec || "");
    setDecider(data.decider || "off");
    setDeciderModel(data.decider_model || "");
    setStt(data.stt || "auto");
    setAllowMock(Boolean(data.allow_mock));
    const fallback = data.fallbackModels?.length
      ? data.fallbackModels
      : [data.defaultModel || DEFAULT_MODEL];
    setModels((prev) => (prev.length ? prev : fallback));
    setMetadata((prev) => ({ ...(data.modelMetadata || {}), ...prev }));
  }, []);

  useEffect(() => {
    let cancelled = false;
    getSettings()
      .then((data) => {
        if (cancelled) return;
        applySettingsToForm(data);
        setLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setLoadError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [applySettingsToForm]);

  useEffect(() => {
    const active = document.activeElement;
    previousFocusRef.current =
      active instanceof HTMLElement && active !== document.body ? active : null;
    return () => {
      const target = previousFocusRef.current;
      previousFocusRef.current = null;
      if (target && target.isConnected) {
        try {
          target.focus({ preventScroll: true });
        } catch {
          target.focus();
        }
      }
    };
  }, []);

  useEffect(() => {
    panelRef.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || e.isComposing) return;
      e.preventDefault();
      onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const handlePanelKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "Tab") return;
    const panel = panelRef.current;
    if (!panel) return;
    const focusables = Array.from(
      panel.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ),
    ).filter((el) => el.getAttribute("aria-hidden") !== "true");
    if (focusables.length === 0) {
      e.preventDefault();
      panel.focus();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === first || active === panel || !panel.contains(active)) {
        e.preventDefault();
        last.focus();
      }
    } else if (active === last || active === panel) {
      e.preventDefault();
      first.focus();
    }
  };

  const choosePreset = (next: string) => {
    setPreset(next);
    if (next === "opencode-go") {
      setBaseUrl((prev) => {
        const genericDefaults = ["", "https://api.openai.com/v1", "https://api.openai.com"];
        return genericDefaults.includes(prev.trim().replace(/\/$/, ""))
          ? (settings?.opencodeGoBaseUrl || DEFAULT_BASE_URL)
          : (prev.trim() || DEFAULT_BASE_URL);
      });
      setModel((prev) => prev.trim() || DEFAULT_MODEL);
      setReasoningEffort((prev) => prev || "none");
    } else {
      setBaseUrl((prev) => (prev === DEFAULT_BASE_URL ? "" : prev));
    }
  };

  const fetchModels = async () => {
    setFetchingModels(true);
    setModelStatus("");
    setError(null);
    try {
      const res = await postModels({
        base_url: baseUrl.trim(),
        api_key: apiKey.trim() || undefined,
        provider_preset: preset,
      });
      const nextModels = res.models?.length ? res.models : [DEFAULT_MODEL];
      setModels(nextModels);
      setMetadata((prev) => ({ ...prev, ...(res.modelMetadata || {}), ...(settings?.modelMetadata || {}) }));
      if (res.error) {
        setModelStatus(`Using fallback catalog (${res.error})`);
      } else {
        setModelStatus(`Fetched ${nextModels.length} models from the provider.`);
      }
      if (!nextModels.includes(model) && nextModels.length > 0 && preset !== "openai-compatible") {
        const preferred = nextModels.includes(DEFAULT_MODEL) ? DEFAULT_MODEL : nextModels[0];
        setModel(preferred);
      }
    } catch (err) {
      setModelStatus("");
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setFetchingModels(false);
    }
  };

  const testDexter = async () => {
    setTestingDexter(true);
    setDexterStatus("");
    try {
      const res = await postDexterTest({ url: dexterUrl.trim() });
      if (res.ok === false) {
        setDexterStatus(res.error || "Dexter connection failed");
      } else {
        const lifecycle = res.modelStatus ? ` · ${res.modelStatus}` : "";
        setDexterStatus(`${res.status || (res.reachable ? "Reachable" : "Not reachable")}${lifecycle}`);
      }
    } catch (err) {
      setDexterStatus(err instanceof Error ? err.message : String(err));
    } finally {
      setTestingDexter(false);
    }
  };

  const resetDefaults = () => {
    setBackend("auto");
    setPreset("opencode-go");
    setBaseUrl(settings?.opencodeGoBaseUrl || DEFAULT_BASE_URL);
    setModel(settings?.defaultModel || DEFAULT_MODEL);
    setReasoningEffort("none");
    setStream(true);
    setDexterUrl(DEFAULT_DEXTER_URL);
    setVerifier("off");
    setVerifierModel("");
    setDecider("off");
    setDeciderModel("");
    setStt("auto");
    setAllowMock(false);
    setClearKey(false);
    setMessage("Defaults loaded — Save & apply to use them.");
    setError(null);
  };

  const save = async () => {
    setSaving(true);
    setMessage("");
    setError(null);
    try {
      const payload: SettingsPayload = {
        backend,
        provider_preset: preset,
        base_url: baseUrl.trim(),
        model: model.trim(),
        reasoning_effort: reasoningEffort,
        stream,
        dexter_url: dexterUrl.trim(),
        verifier,
        verifier_model: verifier === "openai-compatible" || verifier === "ollaya"
          ? verifierModel.trim()
          : "",
        decider,
        decider_model: decider === "openai-compatible" || decider === "ollaya"
          ? deciderModel.trim()
          : "",
        stt,
        allow_mock: allowMock,
      };
      if (clearKey) {
        payload.clear_api_key = true;
      } else if (apiKey.trim()) {
        payload.api_key = apiKey.trim();
      }
      const res = await postSettings(payload);
      if (res.settings) {
        applySettingsToForm(res.settings);
      }
      setApiKey("");
      setClearKey(false);
      if (res.state) onApplied(res.state);
      setMessage("Saved and applied.");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const modelChoices = Array.from(new Set([
    model,
    ...models,
    ...(settings?.fallbackModels || []),
    DEFAULT_MODEL,
  ].filter(Boolean)));
  const effectiveBase = (settings?.opencodeGoBaseUrl || DEFAULT_BASE_URL);
  const keyMasked = settings?.apiKeyMasked || "••••••••";

  return (
    <div className="settingsScreen" role="presentation">
      <div
        ref={panelRef}
        className="settingsPanel"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onKeyDown={handlePanelKeyDown}
      >
        <header className="settingsPanel__head">
          <div>
            <span className="eyebrow">
              <span className="eyebrow__dot" aria-hidden="true" />
              Configuration
            </span>
            <h1 id={titleId} className="settingsPanel__title">Settings</h1>
            <p className="settingsPanel__sub">
              Configure the planner, desktop model, verification and voice. Secrets are stored locally with 0600 permissions and never shown again.
            </p>
          </div>
          <button
            type="button"
            className="settingsPanel__close"
            onClick={onClose}
            aria-label="Close settings"
            title="Back to flight deck (Esc)"
          >
            <XIcon size={16} />
            <span>Back</span>
          </button>
        </header>

        {loading ? (
          <div className="settingsPanel__loading" role="status">Loading settings…</div>
        ) : loadError ? (
          <div className="settingsPanel__error" role="alert">
            <span>{loadError}</span>
            <button type="button" onClick={onClose}>Back</button>
          </div>
        ) : (
          <form
            className="settingsForm"
            onSubmit={(e) => {
              e.preventDefault();
              void save();
            }}
          >
            {state.isMock && (
              <div className={`settingsCallout ${state.mockBlocked ? "settingsCallout--danger" : "settingsCallout--warn"}`} role="status">
                <strong>{state.mockBlocked ? "No real planner configured" : "Offline mock planner active"}</strong>
                <span>
                  {state.mockBlocked
                    ? "Add an OpenCode Go API key below (default model DeepSeek V4.1 Flash 1214), or configure Dexter / an OpenAI-compatible backend. Mock is blocked from running real tasks."
                    : "Demo/mock runs are simulated and never reported as verified. Switch to a real planner to act on your desktop."}
                </span>
              </div>
            )}

            <section className="settingsSection" aria-labelledby={`${baseId}-planner`}>
              <h2 id={`${baseId}-planner`}>Planner / LLM backend</h2>
              <p className="settingsSection__hint">
                Precedence: explicit CLI flags &gt; environment &gt; saved config &gt; defaults. Changes apply live when idle; stop a running task before saving.
              </p>

              <div className="settingsPresetTabs" role="group" aria-label="Provider preset">
                <button
                  type="button"
                  className={`settingsPreset ${preset === "opencode-go" ? "settingsPreset--active" : ""}`}
                  aria-pressed={preset === "opencode-go"}
                  onClick={() => choosePreset("opencode-go")}
                >
                  <span className="settingsPreset__name">OpenCode Go</span>
                  <span className="settingsPreset__note">Default · DeepSeek V4.1 Flash 1214</span>
                </button>
                <button
                  type="button"
                  className={`settingsPreset ${preset === "openai-compatible" ? "settingsPreset--active" : ""}`}
                  aria-pressed={preset === "openai-compatible"}
                  onClick={() => choosePreset("openai-compatible")}
                >
                  <span className="settingsPreset__name">Generic OpenAI-compatible</span>
                  <span className="settingsPreset__note">Any /chat/completions endpoint</span>
                </button>
              </div>

              <div className="settingsGrid">
                <label className="settingsField">
                  <span>Backend strategy</span>
                  <select value={backend} onChange={(e) => setBackend(e.target.value)}>
                    {BACKENDS.map((id) => (
                      <option key={id} value={id}>{BACKEND_LABELS[id] || id}</option>
                    ))}
                  </select>
                  <small>Auto uses OpenCode Go when a key is present; with no key it stays offline mock (blocked from real tasks).</small>
                </label>

                <label className="settingsField">
                  <span>{preset === "opencode-go" ? "Base URL (OpenCode Go)" : "API base URL"}</span>
                  <input
                    type="url"
                    value={baseUrl}
                    onChange={(e) => setBaseUrl(e.target.value)}
                    placeholder={preset === "opencode-go" ? effectiveBase : "https://api.openai.com/v1"}
                    spellCheck={false}
                    autoComplete="off"
                  />
                  {preset === "opencode-go" && (
                    <small>Default: {effectiveBase}</small>
                  )}
                </label>

                <label className="settingsField settingsField--wide">
                  <span>API key</span>
                  <input
                    type="password"
                    value={apiKey}
                    onChange={(e) => {
                      setApiKey(e.target.value);
                      if (e.target.value) setClearKey(false);
                    }}
                    placeholder={settings?.hasApiKey
                      ? `Saved key ${keyMasked} — leave blank to keep`
                      : "Paste your API key (stored locally, never returned)"}
                    autoComplete="new-password"
                    spellCheck={false}
                  />
                  <small>
                    {settings?.hasApiKey
                      ? settings.apiKeySource === "opencode-auth"
                        ? "OpenCode login detected — auto-reused in memory only (never copied into config.json)."
                        : `Key is ${settings.apiKeySource === "env" ? "provided by environment" : "saved privately"}; raw value is never returned by the API.`
                      : "No key saved and no OpenCode login detected. Without a real key, tasks are blocked to avoid fake mock completions."}
                  </small>
                  {settings?.hasApiKey && (
                    <label className="settingsCheck settingsCheck--inline">
                      <input
                        type="checkbox"
                        checked={clearKey}
                        onChange={(e) => {
                          setClearKey(e.target.checked);
                          if (e.target.checked) setApiKey("");
                        }}
                      />
                      <span>Clear saved API key on save</span>
                    </label>
                  )}
                </label>

                <div className="settingsField settingsField--wide">
                  <span>Model</span>
                  <div className="settingsRow">
                    <input
                      type="text"
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                      placeholder={DEFAULT_MODEL}
                      list={`${baseId}-model-list`}
                      spellCheck={false}
                      aria-label="Model name"
                    />
                    <button
                      type="button"
                      className="settingsBtn"
                      onClick={() => void fetchModels()}
                      disabled={fetchingModels}
                    >
                      {fetchingModels ? "Fetching…" : "Fetch models"}
                    </button>
                  </div>
                  <datalist id={`${baseId}-model-list`}>
                    {modelChoices.map((id) => (
                      <option key={id} value={id}>{modelLabel(id, metadata)}</option>
                    ))}
                  </datalist>
                  <div className="settingsModelChoices" role="listbox" aria-label="Available models">
                    {modelChoices.slice(0, 40).map((id) => {
                      const meta = metadata[id];
                      const selected = model === id;
                      return (
                        <button
                          key={id}
                          type="button"
                          role="option"
                          aria-selected={selected}
                          className={`settingsModelChoice ${selected ? "settingsModelChoice--active" : ""}`}
                          onClick={() => setModel(id)}
                          title={meta?.note || meta?.label || id}
                        >
                          <span>{modelLabel(id, metadata)}</span>
                          {meta?.vision === false && <em>text-only</em>}
                          {meta?.vision === true && <em>vision</em>}
                        </button>
                      );
                    })}
                  </div>
                  <small>
                    Default: {settings?.defaultModelLabel || DEFAULT_MODEL_LABEL}{" "}
                    (<code>{settings?.defaultModel || DEFAULT_MODEL}</code>).
                    {modelStatus && <span role="status"> {modelStatus}</span>}
                  </small>
                </div>

                <label className="settingsField">
                  <span>Reasoning / thinking effort</span>
                  <select value={reasoningEffort} onChange={(e) => setReasoningEffort(e.target.value)}>
                    {REASONING_EFFORTS.map((effort) => (
                      <option key={effort} value={effort}>{effort}</option>
                    ))}
                  </select>
                  <small>Default <code>none</code> — disables thinking on DeepSeek V4.1 Flash (lowest latency). “minimal” still thinks.</small>
                </label>

                <label className="settingsCheck settingsField">
                  <input type="checkbox" checked={stream} onChange={(e) => setStream(e.target.checked)} />
                  <span>
                    <strong>Prefer streaming responses</strong>
                    <small>SSE streaming with usage; status shows “Streaming preferred”.</small>
                  </span>
                </label>

                <label className="settingsCheck settingsField">
                  <input type="checkbox" checked={allowMock} onChange={(e) => setAllowMock(e.target.checked)} />
                  <span>
                    <strong>Allow offline mock planner (demo/tests only)</strong>
                    <small>Mock runs are simulated and always marked “Demo/mock planner — not verified”.</small>
                  </span>
                </label>
              </div>
            </section>

            <section className="settingsSection" aria-labelledby={`${baseId}-dexter`}>
              <h2 id={`${baseId}-dexter`}>Desktop model (Dexter)</h2>
              <p className="settingsSection__hint">
                Local Dexter-1 VLA websocket used for grounding in planned / hybrid backends. Leave env URL untouched for external servers.
              </p>
              <div className="settingsGrid">
                <label className="settingsField settingsField--wide">
                  <span>Dexter websocket URL</span>
                  <div className="settingsRow">
                    <input
                      type="text"
                      value={dexterUrl}
                      onChange={(e) => setDexterUrl(e.target.value)}
                      placeholder={DEFAULT_DEXTER_URL}
                      spellCheck={false}
                    />
                    <button
                      type="button"
                      className="settingsBtn"
                      onClick={() => void testDexter()}
                      disabled={testingDexter}
                    >
                      {testingDexter ? "Testing…" : "Test connection"}
                    </button>
                  </div>
                  <small>
                    Loopback ws:// only. {dexterStatus && <span role="status">{dexterStatus}</span>}
                    {state.modelStatus ? ` Current lifecycle: ${state.modelStatus}.` : ""}
                  </small>
                </label>
              </div>
            </section>

            <section className="settingsSection" aria-labelledby={`${baseId}-verify`}>
              <h2 id={`${baseId}-verify`}>Completion verifier</h2>
              <p className="settingsSection__hint">
                Checks planner-done claims before a task counts as complete. OpenAI-compatible verifier defaults to the planner key/endpoint/model when a model is left blank.
              </p>
              <div className="settingsGrid">
                <label className="settingsField">
                  <span>Verifier</span>
                  <select value={verifier} onChange={(e) => setVerifier(e.target.value)}>
                    {VERIFIERS.map((id) => (
                      <option key={id} value={id}>{VERIFIER_LABELS[id] || id}</option>
                    ))}
                  </select>
                  <small>Current: {state.verifier}</small>
                </label>
                {(verifier === "openai-compatible" || verifier === "ollaya") && (
                  <label className="settingsField">
                    <span>{verifier === "ollaya" ? "Ollaya model" : "Verifier model (optional)"}</span>
                    <input
                      type="text"
                      value={verifierModel}
                      onChange={(e) => setVerifierModel(e.target.value)}
                      list={verifier === "ollaya" ? `${baseId}-ollaya-verifier-models` : undefined}
                      placeholder={verifier === "ollaya" ? "d1:3b-vision" : `Default: ${model || DEFAULT_MODEL}`}
                      spellCheck={false}
                    />
                    {verifier === "ollaya" && (
                      <>
                        <datalist id={`${baseId}-ollaya-verifier-models`}>
                          <option value="d1:3b-vision">d1:3b-vision (local, fast)</option>
                        </datalist>
                        <small>Local Ollaya vision model; rejected verdicts escalate to the planner model.</small>
                      </>
                    )}
                  </label>
                )}
              </div>
            </section>

            <section className="settingsSection" aria-labelledby={`${baseId}-decider`}>
              <h2 id={`${baseId}-decider`}>Decision model (voice gate / decider)</h2>
              <p className="settingsSection__hint">
                Gates voice transcripts for addressing/intent before acting. Fail-open on errors (a redacted warning is logged and the request is allowed).
                Ollaya laya threshold is calibrated at 0.60; decima fallback is experimental (~0.30).
              </p>
              <div className="settingsGrid">
                <label className="settingsField">
                  <span>Decider</span>
                  <select value={decider} onChange={(e) => setDecider(e.target.value)}>
                    {DECIDERS.map((id) => (
                      <option key={id} value={id}>{DECIDER_LABELS[id] || id}</option>
                    ))}
                  </select>
                  <small>Current: {state.decider}</small>
                </label>
                {(decider === "openai-compatible" || decider === "ollaya") && (
                  <label className="settingsField">
                    <span>{decider === "ollaya" ? "Ollaya model" : "Decider model (optional)"}</span>
                    <input
                      type="text"
                      value={deciderModel}
                      onChange={(e) => setDeciderModel(e.target.value)}
                      list={decider === "ollaya" ? `${baseId}-ollaya-models` : `${baseId}-model-list`}
                      placeholder={decider === "ollaya" ? "laya:multilingual" : `Default: ${model || DEFAULT_MODEL}`}
                      spellCheck={false}
                    />
                    {decider === "ollaya" && (
                      <datalist id={`${baseId}-ollaya-models`}>
                        <option value="laya:multilingual">laya:multilingual (calibrated)</option>
                        <option value="decima:small">decima:small (experimental fallback)</option>
                      </datalist>
                    )}
                  </label>
                )}
              </div>
            </section>

            <section className="settingsSection" aria-labelledby={`${baseId}-voice`}>
              <h2 id={`${baseId}-voice`}>Speech-to-text (voice input)</h2>
              <p className="settingsSection__hint">
                Local STT only; audio is never retained. Global Ctrl+Space is best-effort under X11 and the browser shortcut works while this page is focused.
              </p>
              <div className="settingsGrid">
                <label className="settingsField">
                  <span>STT backend</span>
                  <select value={stt} onChange={(e) => setStt(e.target.value)}>
                    {STT_BACKENDS.map((id) => (
                      <option key={id} value={id}>{id}</option>
                    ))}
                  </select>
                  <small>auto prefers Hex when installed, then faster-whisper.</small>
                </label>
                <div className="settingsField">
                  <span>Current voice input</span>
                  <div className="settingsStatusBox">
                    <strong>{state.speechInputAvailable ? state.speechInput : "Voice unavailable"}</strong>
                    <span>State: {state.sttState} · Backend: {state.sttBackend} · Recorder: {state.sttRecorder || "none"}</span>
                    <span>Global shortcut: {state.globalShortcut}{state.globalShortcutReason ? ` (${state.globalShortcutReason})` : ""}</span>
                    <span>Output: {state.speechOutput || "unavailable"}</span>
                  </div>
                </div>
              </div>
            </section>

            <section className="settingsSection" aria-labelledby={`${baseId}-stream`}>
              <h2 id={`${baseId}-stream`}>Status</h2>
              <div className="settingsStatusBox">
                <span>Streaming: <strong>{stream ? "Streaming preferred" : "Buffered (non-streaming)"}</strong></span>
                <span>Reasoning effort: <strong>{reasoningEffort}</strong></span>
                <span>Active planner: <strong>{state.provider}</strong>{state.model ? ` · ${state.model}` : ""}</span>
                <span>API key: <strong>{settings?.hasApiKey ? (settings.apiKeySource === "opencode-auth" ? "OpenCode login detected" : `Configured (${settings.apiKeySource})`) : "Not configured"}</strong></span>
                <span>Config file: <code>{settings?.configPath || "~/.config/openskydive/config.json"}</code></span>
              </div>
            </section>

            <div className="settingsFeedback" aria-live="polite">
              {error && <div className="settingsPanel__error" role="alert">{error}</div>}
              {message && <div className="settingsPanel__ok" role="status">{message}</div>}
            </div>

            <footer className="settingsActions">
              <button type="button" className="settingsBtn" onClick={() => void testDexter()} disabled={testingDexter}>
                Test connection
              </button>
              <button type="button" className="settingsBtn" onClick={resetDefaults}>
                Reset defaults
              </button>
              <span className="settingsActions__spacer" />
              <button type="button" className="settingsBtn" onClick={onClose}>
                Cancel
              </button>
              <button type="submit" className="settingsBtn settingsBtn--primary" disabled={saving}>
                {saving ? "Saving…" : "Save & apply"}
              </button>
            </footer>
          </form>
        )}
      </div>
    </div>
  );
}
