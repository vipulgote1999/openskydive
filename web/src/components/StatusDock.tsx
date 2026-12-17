import type { SessionState, Turn } from "../types";
import { cursorPhase } from "../format";
import { SquareIcon } from "../icons";

interface Props {
  state: SessionState;
  turns: Turn[];
  onStop: () => void;
}

export function StatusDock({ state, turns, onStop }: Props) {
  const phase = cursorPhase(state, turns);
  return (
    <div className="statusDockWrap">
      <div className={`statusDock statusDock--${phase.phase}`}>
        <span className="statusDock__dot" aria-hidden="true" />
        <span
          className="statusDock__label"
          role={phase.phase === "error" ? "alert" : undefined}
          aria-live={phase.phase === "error" ? "assertive" : undefined}
        >
          {phase.label}
        </span>
        <span className="statusDock__detail" title={phase.detail}>
          {phase.detail}
        </span>
        {state.running && (
          <button
            type="button"
            className="statusDock__stop"
            onClick={onStop}
            title="Stop the running task (Esc Esc)"
          >
            <SquareIcon size={10} />
            <span>Stop</span>
          </button>
        )}
      </div>
    </div>
  );
}
