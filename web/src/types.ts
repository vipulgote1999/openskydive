export type TurnStatus = "running" | "done" | "stopped" | "error" | "blocked";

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
  demo?: boolean;
  verified?: boolean | null;
  verificationReason?: string | null;
  verificationError?: boolean;
}

export interface SessionState {
  running: boolean;
  sessionState: string | null;
  mode: string;
  listening: boolean;
  listeningActive: boolean;
  listeningLevel: number | null;
  listenMode: string;
  globalShortcut: string;
  globalShortcutAvailable?: boolean;
  globalShortcutReason: string | null;
  speed: number;
  provider: string;
  backend: string;
  model: string | null;
  modelStatus: string | null;
  modelKind: string;
  isMock: boolean;
  mockBlocked: boolean;
  allowMock: boolean;
  hasApiKey: boolean;
  verifier: string;
  decider: string;
  speechInput: string;
  speechInputAvailable: boolean;
  sttBackend: string;
  sttMode: string;
  sttState: string;
  sttRecorder: string | null;
  speechOutput: string;
  streamPreferred: boolean;
  reasoningEffort: string;
  usage: { used_s: number; limit_s: number | null } | null;
  now: number;
}

export interface SettingsPayload {
  backend: string;
  provider_preset: string;
  base_url: string;
  api_key?: string;
  clear_api_key?: boolean;
  model: string;
  reasoning_effort: string;
  stream: boolean;
  dexter_url: string;
  verifier: string;
  verifier_model: string;
  decider: string;
  decider_model: string;
  stt: string;
  allow_mock?: boolean;
}

export interface SafeSettings extends Omit<SettingsPayload, "api_key" | "clear_api_key" | "allow_mock"> {
  allow_mock: boolean;
  hasApiKey: boolean;
  apiKeyMasked: string;
  apiKeySource?: string;
  defaultModel?: string;
  defaultModelLabel?: string;
  opencodeGoBaseUrl?: string;
  fallbackModels?: string[];
  modelMetadata?: Record<string, { label?: string; vision?: boolean; note?: string; canonical?: string }>;
  configPath?: string;
  options?: {
    backends?: string[];
    providerPresets?: string[];
    reasoningEfforts?: string[];
    sttBackends?: string[];
    verifiers?: string[];
    deciders?: string[];
  };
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
