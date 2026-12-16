import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type { SessionState, Turn } from "../types";
import {
  CONTROL_MODES,
  formatElapsed,
  modelShort,
  modelTone,
  orbMode,
} from "../format";
import { useNow } from "../hooks/useNow";
import { SquareIcon } from "../icons";
import bloom from "../assets/bloom.png";

interface Props {
  state: SessionState;
  turns: Turn[];
  onSpeedChange: (value: number) => void;
  onModeChange: (mode: string) => void;
  onStop: () => void;
}

const WAVE_BARS = [0, 1, 2, 3, 4, 5, 6];

export function PresencePanel({ state, turns, onSpeedChange, onModeChange, onStop }: Props) {
  const orb = useMemo(() => orbMode(state, turns), [state, turns]);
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
  const waveStyle = {
    "--level": Math.max(0.16, Math.min(1, level ?? 0.2)),
  } as CSSProperties;

  const fillPct = ((speedDraft - 0.1) / 9.9) * 100;

  return (
    <section className={`presence presence--${orb.mode}`} aria-label="Agent presence and controls">
      <div className="presence__top">
        <span className="eyebrow">
          <span className="eyebrow__dot" aria-hidden="true" />
          Presence
        </span>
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
      </div>

      <div className="orbStage">
        <div className="orb" aria-hidden="true">
          <div className="orb__halo" />
          <div className="orb__aurora orb__aurora--a" />
          <div className="orb__aurora orb__aurora--b" />
          <svg className="orb__rings" viewBox="0 0 360 360">
            <circle className="orbRing orbRing--outer" cx="180" cy="180" r="168" />
            <circle className="orbRing orbRing--dash" cx="180" cy="180" r="146" />
            <circle className="orbRing orbRing--fine" cx="180" cy="180" r="118" />
            <g className="orb__orbit">
              <circle cx="180" cy="32" r="3.2" />
              <circle cx="328" cy="180" r="2" />
              <circle cx="32" cy="180" r="2.4" />
              <circle cx="180" cy="328" r="2" />
            </g>
          </svg>
          <div className="orb__core">
            <img className="orb__bloom" src={bloom} alt="" draggable={false} />
            <span className="orb__glint" />
          </div>
          <span className="orb__satellite orb__satellite--a" />
          <span className="orb__satellite orb__satellite--b" />
          <span className="orb__satellite orb__satellite--c" />
        </div>
      </div>

      <div className="presence__copy">
        <h1 className="presence__title">{orb.title}</h1>
        <p className="presence__sub">{orb.subtitle}</p>
      </div>

      <div className={`voice ${state.listening ? "voice--live" : ""}`}>
        <div className="waveform" style={waveStyle} aria-hidden="true">
          {WAVE_BARS.map((i) => (
            <span key={i} style={{ "--bar": i, "--delay": `${i * 70}ms` } as CSSProperties} />
          ))}
        </div>
        <div className="voice__text">
          <span className="voice__state">
            {state.listening
              ? state.listeningActive
                ? "Listening — persistent"
                : "Listening now"
              : "Voice ready"}
          </span>
          <span className="voice__hint">
            <kbd>Ctrl</kbd> <kbd>Space</kbd> to {state.listening ? "close" : "open"}
          </span>
        </div>
      </div>

      <div className="metrics" aria-label="Live session metrics">
        <div className="metric">
          <span className="metric__label">Model</span>
          <span className={`metric__value tone-${modelTone(state.modelKind)}`}>{modelShort(state)}</span>
        </div>
        <div className="metric">
          <span className="metric__label">Actions</span>
          <span className="metric__value">{focusTurn ? actionCount : "—"}</span>
        </div>
        <div className="metric">
          <span className="metric__label">Elapsed</span>
          <span className="metric__value metric__value--mono">{elapsed}</span>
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
