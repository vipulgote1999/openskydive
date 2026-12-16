import { useEffect, useRef, type KeyboardEvent } from "react";
import { ArrowUpIcon, SquareIcon, SteerIcon, XIcon } from "../icons";

interface Props {
  draft: string;
  setDraft: (value: string) => void;
  running: boolean;
  listening: boolean;
  connected: boolean;
  error: string | null;
  clearError: () => void;
  onRun: (text: string) => Promise<boolean>;
  onSteer: (text: string) => Promise<boolean>;
  onStop: () => Promise<void>;
}

export function Composer({
  draft,
  setDraft,
  running,
  listening,
  connected,
  error,
  clearError,
  onRun,
  onSteer,
  onStop,
}: Props) {
  const taRef = useRef<HTMLTextAreaElement | null>(null);

  const resize = () => {
    const el = taRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  };

  useEffect(() => {
    resize();
  }, [draft]);

  const canSend = draft.trim().length > 0;

  const send = async () => {
    const text = draft.trim();
    if (!text) return;
    const ok = running ? await onSteer(text) : await onRun(text);
    if (ok) {
      setDraft("");
      window.requestAnimationFrame(() => {
        resize();
        taRef.current?.focus();
      });
    }
  };

  const handleKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  };

  return (
    <div className="composerWrap">
      {error && (
        <div className="composerError" role="alert">
          <span>{error}</span>
          <button type="button" onClick={clearError} aria-label="Dismiss error">
            <XIcon size={14} />
          </button>
        </div>
      )}

      <div className={`composer ${running ? "composer--running" : ""} ${listening ? "composer--listening" : ""}`}>
        <div className="composer__glow" aria-hidden="true" />
        {listening && (
          <div className="composer__voiceBadge">
            <span className="composer__voiceDot" aria-hidden="true" />
            Listening
          </div>
        )}
        <label className="srOnly" htmlFor="prompt-input">
          Instruction for OpenSkydive
        </label>
        <textarea
          id="prompt-input"
          ref={taRef}
          className="composer__input"
          rows={1}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKey}
          placeholder={
            running
              ? "Add a steer for the running task…"
              : "Tell OpenSkydive what to do…"
          }
          aria-label="Instruction for OpenSkydive"
          spellCheck={false}
        />
        <div className="composer__actions">
          {running && canSend && (
            <button
              type="button"
              className="sendBtn sendBtn--steer"
              onClick={() => void send()}
              aria-label="Steer the running task"
              title="Steer the running task (Enter)"
            >
              <SteerIcon size={19} />
            </button>
          )}
          {running ? (
            <button
              type="button"
              className="sendBtn sendBtn--stop"
              onClick={() => void onStop()}
              aria-label="Stop the running task"
              title="Stop the task"
            >
              <SquareIcon size={15} />
            </button>
          ) : (
            <button
              type="button"
              className="sendBtn sendBtn--run"
              disabled={!canSend}
              onClick={() => void send()}
              aria-label="Run instruction"
              title="Run instruction (Enter)"
            >
              <ArrowUpIcon size={19} />
            </button>
          )}
        </div>
      </div>

      <div className="composer__foot">
        <div className="composer__hints">
          <span>
            <kbd>Enter</kbd> {running ? "steer" : "run"}
          </span>
          <span>
            <kbd>Shift</kbd>+<kbd>Enter</kbd> newline
          </span>
          <span>
            <kbd>Esc</kbd> <kbd>Esc</kbd> stop
          </span>
        </div>
        <span className={`composer__conn ${connected ? "is-on" : "is-off"}`}>
          <span aria-hidden="true" />
          {connected ? "Local session" : "Reconnecting…"}
        </span>
      </div>
    </div>
  );
}
