import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import type { ConfirmRequest } from "../types";
import { useNow } from "../hooks/useNow";
import { ShieldIcon } from "../icons";

interface Props {
  request: ConfirmRequest;
  onDecision: (requestId: string, approve: boolean) => void | Promise<void>;
}

type DecisionState = "idle" | "sending" | "done";

interface DecisionRecord {
  id: string;
  state: DecisionState;
}

export function ApprovalCard({ request, onDecision }: Props) {
  const now = useNow(true, 100);
  const rawTimeout = request.timeoutSeconds ?? 30;
  const total = Number.isFinite(rawTimeout) ? Math.max(0, rawTimeout) : 30;
  const elapsed = Math.max(0, now / 1000 - request.requestedAt);
  const remaining = total <= 0 ? 0 : Math.max(0, total - elapsed);
  const pct =
    total > 0 ? Math.max(0, Math.min(100, (remaining / total) * 100)) : 0;

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const decisionRef = useRef<DecisionRecord>({ id: request.id, state: "idle" });
  const autoDenied = useRef(false);
  const milestoneRef = useRef<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [settled, setSettled] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const baseId = useId();
  const titleId = `${baseId}-title`;
  const descId = `${baseId}-desc`;
  const actionId = `${baseId}-action`;

  // Remember where focus was before the alertdialog opened so it can be
  // restored when the card unmounts after the approval resolves.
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

  // Reset per-request state before the auto-deny/countdown effects run.
  useEffect(() => {
    decisionRef.current = { id: request.id, state: "idle" };
    autoDenied.current = false;
    milestoneRef.current = null;
    setBusy(false);
    setSettled(false);
    setAnnouncement("");
  }, [request.id]);

  useEffect(() => {
    dialogRef.current?.focus({ preventScroll: true });
  }, [request.id]);

  const decide = useCallback(
    async (approve: boolean, opts?: { auto?: boolean }) => {
      const record = decisionRef.current;
      if (record.id !== request.id || record.state !== "idle") return;
      record.state = "sending";
      setBusy(true);
      try {
        await onDecision(request.id, approve);
        record.state = "done";
        if (decisionRef.current === record) {
          setSettled(true);
          setAnnouncement(
            approve
              ? "Approved for this run."
              : opts?.auto
                ? "Time expired. Action denied automatically."
                : "Action denied.",
          );
        }
      } catch {
        record.state = "idle";
        if (decisionRef.current === record) {
          setAnnouncement("Could not send that decision. Please try again.");
        }
      } finally {
        if (decisionRef.current === record) {
          setBusy(false);
        }
      }
    },
    [onDecision, request.id],
  );

  // Announce coarse countdown milestones rather than every 100ms tick.
  useEffect(() => {
    if (decisionRef.current.id !== request.id) return;
    if (decisionRef.current.state !== "idle") return;
    if (remaining <= 0) {
      if (milestoneRef.current !== 0) {
        milestoneRef.current = 0;
        setAnnouncement("Approval time expired. Denying automatically.");
      }
      return;
    }
    const secs = Math.ceil(remaining);
    const isMilestone =
      secs === 1 || secs === 5 || secs === 10 || (secs > 10 && secs % 10 === 0);
    if (isMilestone && milestoneRef.current !== secs) {
      milestoneRef.current = secs;
      setAnnouncement(`${secs} second${secs === 1 ? "" : "s"} left to approve or deny.`);
    }
  }, [remaining, request.id]);

  // Auto-deny once when the countdown expires. `decide` guards against a
  // manual decision already being sent/settled or a repeated post.
  useEffect(() => {
    if (remaining <= 0 && !autoDenied.current) {
      autoDenied.current = true;
      void decide(false, { auto: true });
    }
  }, [remaining, decide]);

  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || e.isComposing) return;
      e.preventDefault();
      void decide(false);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [decide]);

  const handleDialogKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "Tab") return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusables = Array.from(
      dialog.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ),
    ).filter((el) => el.getAttribute("aria-hidden") !== "true");
    if (focusables.length === 0) {
      e.preventDefault();
      dialog.focus();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === first || active === dialog || !dialog.contains(active)) {
        e.preventDefault();
        last.focus();
      }
    } else if (active === last || active === dialog) {
      e.preventDefault();
      first.focus();
    }
  };

  return (
    <div
      ref={dialogRef}
      className="approval"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={`${descId} ${actionId}`}
      tabIndex={-1}
      onKeyDown={handleDialogKeyDown}
    >
      <div className="approval__icon" aria-hidden="true">
        <ShieldIcon size={21} />
      </div>
      <div className="approval__body">
        <div className="approval__eyebrow">
          <span className="approval__pulse" aria-hidden="true" />
          Safety check
        </div>
        <h3 id={titleId}>Allow this risky action?</h3>
        <p id={descId}>{request.reason}</p>
        <code id={actionId} className="approval__action">{request.action}</code>
        <p className="approval__note">
          It asks before it sends, deletes, or acts somewhere irreversible.
        </p>
        <div className="approval__bar" aria-hidden="true">
          <span style={{ width: `${pct}%` }} />
        </div>
      </div>
      <div className="approval__side">
        <span className="approval__timer" aria-hidden="true">
          {remaining.toFixed(1)}s
        </span>
        <div className="approval__buttons">
          <button
            type="button"
            className="approval__deny"
            onClick={() => void decide(false)}
            disabled={busy || settled}
            aria-keyshortcuts="Escape"
            title="Deny (Esc)"
          >
            Deny
          </button>
          <button
            type="button"
            className="approval__allow"
            onClick={() => void decide(true)}
            disabled={busy || settled}
          >
            Allow once
          </button>
        </div>
      </div>
      <div className="srOnly" aria-live="polite" aria-atomic="true">
        {announcement}
      </div>
    </div>
  );
}
