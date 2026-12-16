import type { SessionState } from "../types";
import { backendLabel, providerLabel } from "../format";
import { BrandGlyph, WifiIcon, WifiOffIcon } from "../icons";

interface Props {
  state: SessionState;
  connected: boolean;
}

export function TopBar({ state, connected }: Props) {
  const status = state.listening
    ? "listening"
    : state.sessionState === "paused-by-user"
      ? "paused"
      : state.running
        ? "running"
        : "idle";
  const label =
    status === "listening"
      ? "Listening"
      : status === "paused"
        ? "Paused for you"
        : status === "running"
          ? "In flight"
          : "Standing by";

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

      <div className={`statusPill statusPill--${status}`} role="status" aria-live="polite">
        <span className="statusPill__pulse" aria-hidden="true" />
        <span>{label}</span>
      </div>

      <div className="topbar__right">
        <div className="chips" aria-label="Active stack">
          <span className="chip" title="Planner / provider">
            <span className="chip__key">planner</span>
            {providerLabel(state.provider)}
          </span>
          <span className="chip" title="Desktop backend">
            <span className="chip__key">surface</span>
            {backendLabel(state.backend)}
          </span>
        </div>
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
