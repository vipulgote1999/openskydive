import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type { SessionState, Turn } from "../types";
import {
  cursorPhase,
  formatElapsed,
  modelShort,
  modelTone,
  orbMode,
  plannerProviderLabel,
  sttShort,
  voicePanelState,
} from "../format";
import { useNow } from "../hooks/useNow";
import { AlertIcon, CheckIcon, MicIcon, PauseIcon, SquareIcon } from "../icons";

interface Props {
  state: SessionState;
  turns: Turn[];
  onSpeedChange: (value: number) => void;
  onStop: () => void;
  onToggleListen: (enabled?: boolean) => void;
  onOpenSettings: () => void;
}

const WAVE_BARS = [0, 1, 2, 3, 4, 5, 6];

export function PresencePanel({
  state,
  turns,
  onSpeedChange,
  onStop,
  onToggleListen,
  onOpenSettings,
}: Props) {
  const voice = voicePanelState(state);
  const orb = useMemo(() => orbMode(state, turns), [state, turns]);
  const phase = useMemo(() => cursorPhase(state, turns), [state, turns]);
  const active = state.running || state.listening || state.sessionState === "paused-by-user";
  const now = useNow(active);
  const [speedDraft, setSpeedDraft] = useState(state.speed);
  const [dragging, setDragging] = useState(false);
  const draggingRef = useRef(false);
  const committedSpeedRef = useRef(state.speed);
  const lastPropSpeedRef = useRef(state.speed);

  useEffect(() => {
    const propChanged = state.speed !== lastPropSpeedRef.current;
    lastPropSpeedRef.current = state.speed;
    if (dragging || !propChanged) return;
    setSpeedDraft(state.speed);
    committedSpeedRef.current = state.speed;
  }, [state.speed, dragging]);

  const commitSpeed = (rawValue: number) => {
    const value = Number(rawValue);
    if (!Number.isFinite(value)) return;
    if (value === committedSpeedRef.current) return;
    committedSpeedRef.current = value;
    onSpeedChange(value);
  };

  const startDrag = () => {
    draggingRef.current = true;
    setDragging(true);
  };

  const finishDrag = (rawValue: number) => {
    if (draggingRef.current) {
      draggingRef.current = false;
      setDragging(false);
    }
    commitSpeed(rawValue);
  };

  const activeTurn = [...turns].reverse().find((t) => t.status === "running");
  const latestTurn = turns.length ? turns[turns.length - 1] : null;
  const focusTurn = activeTurn || latestTurn;

  const elapsed = useMemo(() => {
    if (!focusTurn) return "—";
    if (focusTurn.status === "running") {
      return formatElapsed((now - focusTurn.startedAt * 1000) / 1000);
    }
    if (focusTurn.finishedAt) {
      return formatElapsed(focusTurn.finishedAt - focusTurn.startedAt);
    }
    return "—";
  }, [focusTurn, now]);

  const actionCount = focusTurn
    ? focusTurn.status === "running"
      ? focusTurn.events.filter((e) =>
          ["executed", "overlay", "speak", "dry-run"].includes(e.kind)).length
      : focusTurn.executed.length + (focusTurn.wouldExecute?.length ?? 0)
    : 0;

  const level = state.listeningLevel;
  const levelValue = Math.max(0.16, Math.min(1, level ?? 0.2));
  const presenceStyle = { "--level": levelValue } as CSSProperties;
  const waveStyle = { "--level": levelValue } as CSSProperties;

  const fillPct = ((speedDraft - 0.1) / 9.9) * 100;

  return (
    <section
      className={`presence presence--${orb.mode} presence--phase-${phase.phase}`}
      data-phase={phase.phase}
      aria-label="Agent presence and controls"
      style={presenceStyle}
    >
      <div className="presence__top">
        <span className="eyebrow">
          <span className="eyebrow__dot" aria-hidden="true" />
          Presence
        </span>
        <span
          className={`phaseBadge phaseBadge--${phase.phase}`}
          title={phase.detail}
        >
          <span className="phaseBadge__dot" aria-hidden="true" />
          <span className="phaseBadge__label">{phase.label}</span>
          <span className="phaseBadge__caption">{orb.caption}</span>
        </span>
      </div>

      <div className="orbStage">
        <div className="orb" aria-hidden="true">
          <span className="orb__ring orb__ring--one" />
          <span className="orb__ring orb__ring--two" />
          <span className="orb__ring orb__ring--three" />
          <span className="orb__shimmer" />
          <div className="orb__core">
            <svg className="orb__mark" viewBox="0 0 160 160" fill="none">
              <defs>
                <linearGradient
                  id="presenceDrop"
                  x1="30"
                  y1="18"
                  x2="130"
                  y2="142"
                  gradientUnits="userSpaceOnUse"
                >
                  <stop offset="0" stopColor="#ffa172" />
                  <stop offset="0.55" stopColor="#ff6233" />
                  <stop offset="1" stopColor="#e34a1c" />
                </linearGradient>
              </defs>
              <path
                className="orb__drop"
                d="M80 17c0 0 44 44 44 75 0 25-20 44-44 44s-44-19-44-44c0-31 44-75 44-75Z"
                fill="url(#presenceDrop)"
              />
              <path
                className="orb__gloss"
                d="M58 83c2-16 11-30 23-43-6 15-6 28-1 40-9 2-17 8-21 17-3-5-1-10-1-14Z"
                fill="#fff"
                opacity="0.3"
              />
              <path
                className="orb__cursor"
                d="M79 75l38 15.6-15.8 4.9 9.4 17.5-9.2 4.3-9.5-18.6-12.4 10.4L79 75Z"
                fill="#fff"
              />
            </svg>
            {phase.phase === "done" && (
              <span className="orb__badge orb__badge--done">
                <CheckIcon size={15} />
              </span>
            )}
            {phase.phase === "paused" && (
              <span className="orb__badge orb__badge--paused">
                <PauseIcon size={13} />
              </span>
            )}
            {phase.phase === "error" && (
              <span className="orb__badge orb__badge--error">
                <AlertIcon size={13} />
              </span>
            )}
          </div>
          <span className="orb__orbit">
            <i />
          </span>
          <span className="orb__spark orb__spark--a" />
          <span className="orb__spark orb__spark--b" />
        </div>
      </div>

      <div className="presence__copy">
        <h1 className="presence__title">{orb.title}</h1>
        <p className="presence__sub">{orb.subtitle}</p>
      </div>

      <div
        className={`voice ${state.listening ? "voice--live" : ""} ${state.listeningActive ? "voice--active" : ""} ${voice.unavailable ? "voice--unavailable" : ""}`}
      >
        <div className="voice__main">
          <div className="voice__meter">
            <div className="waveform" style={waveStyle} aria-hidden="true">
              {WAVE_BARS.map((i) => (
                <span key={i} style={{ "--bar": i, "--delay": `${i * 70}ms` } as CSSProperties} />
              ))}
            </div>
            <div className="voice__text">
              <span className="voice__state" title={state.speechInput}>
                {voice.label}
              </span>
              <span className="voice__hint" title={state.speechInput}>
                {voice.unavailable ? state.speechInput : voice.hint}
              </span>
              <span className="voice__meta">
                <span
                  className="voice__backend"
                  title={`${state.speechInput}${state.speechOutput ? ` · ${state.speechOutput}` : ""}`}
                >
                  STT: {state.speechInputAvailable ? `${sttShort(state)} · ${state.speechInput}` : state.speechInput}
                  {state.sttRecorder ? ` · mic ${state.sttRecorder}` : ""}
                </span>
                <span className={`voice__sttState voice__sttState--${state.sttState || "idle"}`}>
                  {state.sttState || "idle"}
                </span>
              </span>
            </div>
          </div>
          <div className="voice__control">
            <button
              type="button"
              className={`voice__btn ${state.listeningActive ? "voice__btn--active" : ""}`}
              aria-pressed={state.listeningActive}
              aria-label={state.listeningActive ? "Stop listening" : "Listen"}
              disabled={!state.speechInputAvailable}
              title={
                !state.speechInputAvailable
                  ? (state.speechInput || "Voice unavailable — configure STT in Settings")
                  : state.listeningActive
                    ? `Stop listening (${state.listenMode === "ptt" ? "Ctrl+Space push-to-talk" : "Ctrl+Space"})\n${state.speechInput}`
                    : `Start listening (Ctrl+Space)\n${state.speechInput}`
              }
              onClick={() => onToggleListen(!state.listeningActive)}
            >
              <span className="voice__rings" aria-hidden="true">
                <i />
                <i />
                <i />
              </span>
              <MicIcon size={14} />
              <span>{state.listeningActive ? "Stop listening" : "Listen"}</span>
            </button>
            <span className="voice__keys" aria-hidden="true">
              <kbd>Ctrl</kbd>
              <span>+</span>
              <kbd>Space</kbd>
            </span>
          </div>
        </div>
        {(state.listening || state.listeningActive) && (
          <span className="voice__liveHint">
            <span className="voice__liveDot" aria-hidden="true" />
            {state.listenMode === "ptt"
              ? "Push-to-talk active — rings follow your voice"
              : "Rings follow your voice"}
          </span>
        )}
      </div>
      {voice.unavailable && (
        <button type="button" className="voiceSetupLink" onClick={onOpenSettings}>
          Voice unavailable — open Settings to configure STT / mic
        </button>
      )}

      <div className="metrics" aria-label="Live session metrics">
        <div className="metric">
          <span className="metric__label">Planner model</span>
          <span
            className={`metric__value tone-${state.isMock ? "warn" : modelTone(state.modelKind)}`}
            title={`${plannerProviderLabel(state)}${state.model ? ` · ${state.model}` : ""}${state.modelStatus ? ` · ${state.modelStatus}` : ""}`}
          >
            {modelShort(state)}
          </span>
          <span className="metric__note">
            {state.isMock ? "Mock planner" : plannerProviderLabel(state)}
          </span>
        </div>
        <div className="metric">
          <span className="metric__label">Actions</span>
          <span className="metric__value">{focusTurn ? actionCount : "—"}</span>
          <span className="metric__note">{focusTurn ? (focusTurn.status === "running" ? "in progress" : "this turn") : "no turns yet"}</span>
        </div>
        <div className="metric">
          <span className="metric__label">Elapsed</span>
          <span className="metric__value metric__value--mono">{elapsed}</span>
          <span className="metric__note">{focusTurn?.status === "running" ? "live" : "last turn"}</span>
        </div>
      </div>

      <div className="speed">
        <div className="speed__head">
          <label htmlFor="cursor-speed">Cursor pace</label>
          <span className="speed__value">{speedDraft.toFixed(1)}×</span>
        </div>
        <input
          id="cursor-speed"
          className="speed__range"
          type="range"
          min={0.1}
          max={10}
          step={0.1}
          value={speedDraft}
          aria-label="Cursor speed"
          aria-valuetext={`${speedDraft.toFixed(1)}× cursor pace`}
          style={{ "--fill": `${fillPct}%` } as CSSProperties}
          onPointerDown={(e) => {
            try {
              e.currentTarget.setPointerCapture(e.pointerId);
            } catch {
              /* pointer capture is a nice-to-have for older engines */
            }
            startDrag();
          }}
          onPointerUp={(e) => finishDrag(Number(e.currentTarget.value))}
          onPointerCancel={(e) => finishDrag(Number(e.currentTarget.value))}
          onLostPointerCapture={(e) => finishDrag(Number(e.currentTarget.value))}
          onBlur={(e) => finishDrag(Number(e.currentTarget.value))}
          onKeyUp={(e) => {
            if (!draggingRef.current) commitSpeed(Number(e.currentTarget.value));
          }}
          onChange={(e) => {
            const v = Number(e.target.value);
            setSpeedDraft(v);
            if (!draggingRef.current) commitSpeed(v);
          }}
        />
        <div className="speed__ticks" aria-hidden="true">
          <span>Deliberate</span>
          <span>Brisk</span>
          <span>Instant</span>
        </div>
      </div>

      <div className="safety">
        <div className="safety__text">
          <span className="safety__keys">
            <kbd>Esc</kbd>
            <kbd>Esc</kbd>
          </span>
          <span>always takes the wheel back</span>
        </div>
        {state.running && (
          <button type="button" className="safety__stop" onClick={onStop}>
            <SquareIcon size={10} />
            Stop now
          </button>
        )}
      </div>
      <p className="presence__privacy">
        Frames stay in memory unless you opt in to saving them.
      </p>
    </section>
  );
}
