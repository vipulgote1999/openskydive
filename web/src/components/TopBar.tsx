import type { SessionState, Turn } from "../types";
import {
  CONTROL_MODES,
  backendLabel,
  componentStatusLabel,
  cursorPhase,
  plannerProviderLabel,
  modelShort,
  sttShort,
} from "../format";
import { BrandGlyph, SettingsIcon, WifiIcon, WifiOffIcon } from "../icons";

interface Props {
  state: SessionState;
  turns: Turn[];
  connected: boolean;
  onOpenSettings: () => void;
  onModeChange: (mode: string) => void;
}

export function TopBar({ state, turns, connected, onOpenSettings, onModeChange }: Props) {
  const phase = cursorPhase(state, turns);
  const voiceDetail = state.listeningActive
    ? "listening"
    : state.sttState || "idle";
  const modelName = modelShort(state);
  const plannerName = plannerProviderLabel(state);

  return (
    <header className="topbar">
      <div className="brand">
        <span className="brand__mark">
          <BrandGlyph size={34} />
        </span>
        <span className="brand__line">
          <span className="brand__name">OpenSkydive</span>
          <span className="brand__sub">Desktop flight deck</span>
        </span>
      </div>

      <div className="topbar__center">
        <div
          className="modeSwitch"
          role="group"
          aria-label="Control mode"
          title={state.running ? "Stop the task before switching mode" : undefined}
        >
          {CONTROL_MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              className={`modeBtn ${state.mode === m.id ? "modeBtn--active" : ""}`}
              data-mode={m.id}
              aria-pressed={state.mode === m.id}
              disabled={state.running && state.mode !== m.id}
              title={m.hint}
              onClick={() => onModeChange(m.id)}
            >
              {m.label}
            </button>
          ))}
        </div>
        <div
          className={`statusPill statusPill--${phase.phase}`}
          role="status"
          aria-live="polite"
          title={phase.detail}
        >
          <span className="statusPill__pulse" aria-hidden="true" />
          <span>{phase.label}</span>
        </div>
      </div>

      <div className="topbar__right">
        <div className="chips" aria-label="Active stack">
          <span
            className={`chip chip--planner ${state.isMock ? "chip--warn" : ""}`}
            title={`Planner: ${state.provider}${state.model ? ` · ${state.model}` : ""}${state.modelStatus ? ` · ${state.modelStatus}` : ""}`}
          >
            <span className="chip__key">planner</span>
            <span className="chip__val">
              {state.isMock ? "Mock offline" : `${plannerName} · ${modelName}`}
            </span>
          </span>
          <span className="chip chip--surface" title="Desktop backend">
            <span className="chip__key">surface</span>
            <span className="chip__val">{backendLabel(state.backend)}</span>
          </span>
          <span className="chip chip--verify" title={`Completion verifier: ${state.verifier}`}>
            <span className="chip__key">verify</span>
            <span className="chip__val">{componentStatusLabel(state.verifier)}</span>
          </span>
          <span className="chip chip--decider" title={`Voice gate decider: ${state.decider}`}>
            <span className="chip__key">decider</span>
            <span className="chip__val">{componentStatusLabel(state.decider)}</span>
          </span>
          <span
            className={`chip chip--voice ${!state.speechInputAvailable ? "chip--warn" : ""}`}
            title={`${state.speechInput} · ${state.sttState}${state.sttRecorder ? ` · mic ${state.sttRecorder}` : ""}`}
          >
            <span className="chip__key">voice</span>
            <span className="chip__val">
              {state.speechInputAvailable
                ? `${sttShort(state)} · ${voiceDetail}`
                : "unavailable"}
            </span>
          </span>
        </div>
        <button
          type="button"
          className="settingsOpen"
          onClick={onOpenSettings}
          aria-label="Open settings"
          title="Open Settings (provider, API key, verifier, voice)"
        >
          <SettingsIcon size={15} />
          <span>Settings</span>
        </button>
        <span
          className={`conn ${connected ? "conn--on" : "conn--off"}`}
          title={connected ? "Live session stream connected" : "Reconnecting to the local session…"}
        >
          {connected ? <WifiIcon size={14} /> : <WifiOffIcon size={14} />}
          <span>{connected ? "Live" : "Reconnecting"}</span>
        </span>
      </div>
    </header>
  );
}
