import { useEffect, useRef, useState } from "react";
import type { ConfirmRequest } from "../types";
import { useNow } from "../hooks/useNow";
import { ShieldIcon } from "../icons";

interface Props {
  request: ConfirmRequest;
  onDecision: (requestId: string, approve: boolean) => void | Promise<void>;
}

export function ApprovalCard({ request, onDecision }: Props) {
  const now = useNow(true, 100);
  const total = Math.max(1, request.timeoutSeconds || 30);
  const elapsed = Math.max(0, now / 1000 - request.requestedAt);
  const remaining = Math.max(0, total - elapsed);
  const pct = Math.max(0, Math.min(100, (remaining / total) * 100));
  const autoDenied = useRef(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    autoDenied.current = false;
    setBusy(false);
  }, [request.id]);

  useEffect(() => {
    if (remaining <= 0 && !autoDenied.current) {
      autoDenied.current = true;
      setBusy(true);
      void onDecision(request.id, false);
    }
  }, [remaining, request.id, onDecision]);

  const decide = async (approve: boolean) => {
    if (busy) return;
    setBusy(true);
    await onDecision(request.id, approve);
  };

  return (
    <div
      className="approval"
      role="alertdialog"
      aria-modal="false"
      aria-labelledby="approval-title"
      aria-describedby="approval-desc"
    >
      <div className="approval__icon" aria-hidden="true">
        <ShieldIcon size={21} />
      </div>
      <div className="approval__body">
        <div className="approval__eyebrow">
          <span className="approval__pulse" aria-hidden="true" />
          Safety check
        </div>
        <h3 id="approval-title">Allow this risky action?</h3>
        <p id="approval-desc">{request.reason}</p>
        <code className="approval__action">{request.action}</code>
        <div className="approval__bar" aria-hidden="true">
          <span style={{ width: `${pct}%` }} />
        </div>
      </div>
      <div className="approval__side">
        <span className="approval__timer" aria-label={`${remaining.toFixed(0)} seconds left`}>
          {remaining.toFixed(1)}s
        </span>
        <div className="approval__buttons">
          <button
            type="button"
            className="approval__deny"
            onClick={() => void decide(false)}
            disabled={busy}
          >
            Deny
          </button>
          <button
            type="button"
            className="approval__allow"
            onClick={() => void decide(true)}
            disabled={busy}
          >
            Allow once
          </button>
        </div>
      </div>
    </div>
  );
}
