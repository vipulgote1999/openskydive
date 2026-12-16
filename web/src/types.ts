export type TurnStatus = "running" | "done" | "stopped" | "error";

export interface SessionEvent {
  kind: string;
  text: string;
  action: string;
  args: Record<string, unknown> | null;
  ts: number;
}

export interface Turn {
  id: string;
  instruction: string;
  inputMode: string;
  status: TurnStatus;
  startedAt: number;
  finishedAt: number | null;
  events: SessionEvent[];
  summary: string | null;
  executed: string[];
  wouldExecute: string[];
  blocked: string[];
  denied: string[];
  stoppedBy: string | null;
  error?: string;
}

export interface SessionState {
  running: boolean;
  sessionState: string | null;
  mode: string;
  listening: boolean;
  listeningActive: boolean;
  listeningLevel: number | null;
  speed: number;
  provider: string;
  backend: string;
  model: string | null;
  modelKind: string;
  usage: { used_s: number; limit_s: number | null } | null;
  now: number;
}

export interface ConfirmRequest {
  id: string;
  action: string;
  kind: string;
  reason: string;
  timeoutSeconds: number;
  requestedAt: number;
}

export interface Snapshot {
  turns: Turn[];
  state: SessionState;
  pendingConfirm?: ConfirmRequest | null;
  now: number;
}

export type StreamEvent =
  | { type: "snapshot"; turns: Turn[]; state: SessionState; pendingConfirm?: ConfirmRequest | null; now: number }
  | { type: "event"; turnId: string | null; event: SessionEvent }
  | { type: "turn_started"; turnId: string; turn: Turn; snapshot: Snapshot }
  | { type: "turn_finished"; turnId: string; turn: Turn | null; snapshot: Snapshot }
  | { type: "state"; state: SessionState }
  | { type: "confirm_request"; request: ConfirmRequest }
  | { type: "confirm_resolved"; requestId: string; approved: boolean; timedOut?: boolean }
  | { type: "shutdown"; ok: boolean };
