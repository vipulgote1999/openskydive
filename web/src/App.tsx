import { useCallback, useEffect, useState } from "react";
import { useSkydive } from "./hooks/useSkydive";
import { TopBar } from "./components/TopBar";
import { StatusDock } from "./components/StatusDock";
import { PresencePanel } from "./components/PresencePanel";
import { FlightLog } from "./components/FlightLog";
import { Composer } from "./components/Composer";
import { ApprovalCard } from "./components/ApprovalCard";
import { SettingsScreen } from "./components/SettingsScreen";

export default function App() {
  const sk = useSkydive();
  const [draft, setDraft] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);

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

  // Browser-level Ctrl+Space toggles persistent listening. Ignored while the
  // user is typing in the composer or any other input/textarea/select.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!(e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey)) return;
      if (e.code !== "Space" && e.key !== " ") return;
      if (e.defaultPrevented || e.isComposing) return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toLowerCase();
      if (
        tag === "input" ||
        tag === "textarea" ||
        tag === "select" ||
        target?.isContentEditable ||
        document.activeElement?.getAttribute("role") === "textbox"
      ) {
        return;
      }
      e.preventDefault();
      if (e.repeat) return;
      void sk.setListening(!sk.state.listeningActive);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [sk.setListening, sk.state.listeningActive]);

  return (
    <div className={`app ${sk.loaded ? "app--ready" : ""}`}>
      <div className="backdrop" aria-hidden="true">
        <span className="backdrop__blob backdrop__blob--coral" />
        <span className="backdrop__blob backdrop__blob--sky" />
        <span className="backdrop__blob backdrop__blob--peach" />
        <span className="backdrop__grid" />
      </div>

      <TopBar
        state={sk.state}
        turns={sk.turns}
        connected={sk.connected}
        onOpenSettings={() => setSettingsOpen(true)}
        onModeChange={(m) => void sk.setMode(m)}
      />

      <StatusDock
        state={sk.state}
        turns={sk.turns}
        onStop={() => void sk.stop()}
      />

      <div className="deck">
        <PresencePanel
          state={sk.state}
          turns={sk.turns}
          onSpeedChange={(v) => void sk.setSpeed(v)}
          onStop={() => void sk.stop()}
          onToggleListen={(enabled) => void sk.setListening(enabled)}
          onOpenSettings={() => setSettingsOpen(true)}
        />
        <main className="flightPanel">
          <FlightLog
            turns={sk.turns}
            state={sk.state}
            onPickPrompt={handlePick}
            onOpenSettings={() => setSettingsOpen(true)}
          />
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
      {settingsOpen && (
        <SettingsScreen
          state={sk.state}
          onClose={() => setSettingsOpen(false)}
          onApplied={sk.applyExternalState}
        />
      )}
    </div>
  );
}
