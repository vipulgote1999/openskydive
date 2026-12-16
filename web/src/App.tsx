import { useCallback, useEffect, useRef, useState } from "react";
import { useSkydive } from "./hooks/useSkydive";
import { TopBar } from "./components/TopBar";
import { PresencePanel } from "./components/PresencePanel";
import { FlightLog } from "./components/FlightLog";
import { Composer } from "./components/Composer";
import { ApprovalCard } from "./components/ApprovalCard";

export default function App() {
  const sk = useSkydive();
  const [draft, setDraft] = useState("");
  const appRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = appRef.current;
    if (!el) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
    let raf = 0;
    let nx = 0.62;
    let ny = 0.34;
    const onMove = (e: PointerEvent) => {
      nx = e.clientX / Math.max(1, window.innerWidth);
      ny = e.clientY / Math.max(1, window.innerHeight);
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        el.style.setProperty("--mx", `${(nx * 100).toFixed(2)}%`);
        el.style.setProperty("--my", `${(ny * 100).toFixed(2)}%`);
      });
    };
    window.addEventListener("pointermove", onMove, { passive: true });
    return () => {
      window.removeEventListener("pointermove", onMove);
      if (raf) window.cancelAnimationFrame(raf);
    };
  }, []);

  const handlePick = useCallback((text: string) => {
    setDraft(text);
    window.requestAnimationFrame(() => {
      const el = document.getElementById("prompt-input") as HTMLTextAreaElement | null;
      if (el) {
        el.focus();
        el.setSelectionRange(text.length, text.length);
      }
    });
  }, []);

  return (
    <div ref={appRef} className={`app ${sk.loaded ? "app--ready" : ""}`}>
      <div className="ambient ambient--one" aria-hidden="true" />
      <div className="ambient ambient--two" aria-hidden="true" />
      <div className="ambient ambient--three" aria-hidden="true" />
      <div className="gridVeil" aria-hidden="true" />
      <div className="spotlight" aria-hidden="true" />
      <div className="grain" aria-hidden="true" />

      <TopBar state={sk.state} connected={sk.connected} />

      <div className="deck">
        <PresencePanel
          state={sk.state}
          turns={sk.turns}
          onSpeedChange={(v) => void sk.setSpeed(v)}
          onModeChange={(m) => void sk.setMode(m)}
          onStop={() => void sk.stop()}
        />
        <main className="flightPanel">
          <FlightLog turns={sk.turns} state={sk.state} onPickPrompt={handlePick} />
          {sk.pendingConfirm && (
            <ApprovalCard
              request={sk.pendingConfirm}
              onDecision={sk.decideConfirm}
            />
          )}
          <Composer
            draft={draft}
            setDraft={setDraft}
            running={sk.state.running}
            listening={sk.state.listening}
            connected={sk.connected}
            error={sk.error}
            clearError={sk.clearError}
            onRun={sk.run}
            onSteer={sk.steer}
            onStop={sk.stop}
          />
        </main>
      </div>
    </div>
  );
}
