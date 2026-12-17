import type { SessionEvent, SessionState, Turn } from "./types";

export type Tone = "done" | "info" | "warn" | "danger" | "paused" | "user";

export interface EventPresentation {
  label: string;
  detail: string;
  tone: Tone;
  glyph: string;
  meta?: string;
}

const ACTION_LABEL: Record<string, { label: string; glyph: string }> = {
  click: { label: "Click", glyph: "cursor" },
  double_click: { label: "Double click", glyph: "cursor" },
  right_click: { label: "Right click", glyph: "cursor" },
  move: { label: "Move pointer", glyph: "cursor" },
  drag: { label: "Drag", glyph: "cursor" },
  scroll: { label: "Scroll", glyph: "scroll" },
  type: { label: "Type text", glyph: "keyboard" },
  key: { label: "Press key", glyph: "keyboard" },
  wait: { label: "Wait", glyph: "timer" },
  open_app: { label: "Open app", glyph: "window" },
  activate_window: { label: "Focus window", glyph: "window" },
  annotate: { label: "Annotate screen", glyph: "sparkle" },
  overlay_text: { label: "Show note", glyph: "message" },
  overlay_style: { label: "Restyle overlay", glyph: "sparkle" },
  speak: { label: "Speak", glyph: "volume" },
  send_message: { label: "Send message", glyph: "message" },
  delete_file: { label: "Delete file", glyph: "danger" },
};

export function parseAction(action: string): { label: string; detail: string; glyph: string } {
  const text = (action || "").trim();
  if (!text) return { label: "Action", detail: "", glyph: "cursor" };
  const idx = text.indexOf(" ");
  const verb = idx === -1 ? text : text.slice(0, idx);
  const detail = idx === -1 ? "" : text.slice(idx + 1).trim();
  const entry = ACTION_LABEL[verb];
  return {
    label: entry?.label || titleCase(verb.replace(/_/g, " ")),
    detail,
    glyph: entry?.glyph || "cursor",
  };
}

export function titleCase(s: string): string {
  return s.replace(/\b\w/g, (c) => c.toUpperCase());
}

export function formatTime(tsSeconds: number | null | undefined): string {
  if (!tsSeconds) return "";
  const d = new Date(tsSeconds * 1000);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function formatElapsed(seconds: number): string {
  const s = Math.max(0, seconds);
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  const r = Math.round(s % 60);
  return `${m}m ${String(r).padStart(2, "0")}s`;
}

export function formatClock(tsSeconds: number): string {
  const d = new Date(tsSeconds * 1000);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function eventFlag(ev: SessionEvent, keys: string[]): boolean | null {
  const args = ev.args;
  if (!args || typeof args !== "object") return null;
  for (const key of keys) {
    if (!(key in args)) continue;
    const value = args[key];
    if (typeof value === "boolean") return value;
    if (typeof value === "number") return value !== 0;
    if (typeof value === "string") {
      const normalized = value.trim().toLowerCase();
      if (["true", "yes", "ok", "okay", "1", "pass", "passed", "success", "verified"].includes(normalized)) {
        return true;
      }
      if (["false", "no", "0", "fail", "failed", "error", "unverified"].includes(normalized)) {
        return false;
      }
    }
  }
  return null;
}

function verificationStatus(ev: SessionEvent): boolean | null {
  const flag = eventFlag(ev, ["verified", "ok", "success", "passed"]);
  if (flag !== null) return flag;
  const text = (ev.text || "").trim();
  if (!text) return null;
  // Session verify events lead with an explicit status:
  //   "attempt N: verified (...) — <reason>"
  //   "attempt N: not verified (...) — <reason>"
  // Parse only that prefix; the reason may contain "error", "failed", "no", etc.
  const attempt = /^\s*attempt\s+\d+\s*:\s*(not\s+verified|verified)\b/i.exec(
    text,
  );
  if (attempt) return !/^not\b/i.test(attempt[1]);
  const leading = /^\s*(not\s+verified|verified)\b/i.exec(text);
  if (leading) return !/^not\b/i.test(leading[1]);
  return null;
}

export function presentEvent(
  ev: SessionEvent,
  context?: { blocked?: boolean; demo?: boolean },
): EventPresentation {
  const parsed = parseAction(ev.action);
  switch (ev.kind) {
    case "executed": {
      const riskMatch = /\bml=([\d.]+)/.exec(ev.text || "");
      const ml = riskMatch ? Number(riskMatch[1]) : 0;
      return {
        label: parsed.label,
        detail: parsed.detail || ev.text || "",
        tone: "done",
        glyph: parsed.glyph,
        meta: ml >= 0.01 ? `ML ${ml.toFixed(2)}` : undefined,
      };
    }
    case "blocked":
      return {
        label: "Blocked by safety guard",
        detail: ev.text || parsed.detail,
        tone: "warn",
        glyph: "shield",
      };
    case "denied-risky": {
      const text = (ev.text || "").trim();
      const lower = text.toLowerCase();
      const timedOut = /\btimed?\s*out\b|\btimeout\b|auto[- ]?den/.test(lower);
      const awaiting =
        !timedOut &&
        /\b(needs?|requires?|awaiting|pending|waiting\s+for)\b.*\bapproval\b/.test(lower) &&
        !/\b(not\s+confirmed|denied|deny|refus|declin|reject)\b/.test(lower);
      return {
        label: timedOut ? "Approval timed out" : awaiting ? "Needs approval" : "Action denied",
        detail: ev.action || text || "Risky action was not run.",
        tone: "warn",
        glyph: "shield",
      };
    }
    case "action-failed":
      return {
        label: "Action failed",
        detail: ev.text || parsed.detail,
        tone: "danger",
        glyph: "alert",
      };
    case "provider-error":
      return {
        label: "Model error",
        detail: ev.text || "The provider did not respond.",
        tone: "danger",
        glyph: "alert",
      };
    case "error":
      return { label: "Error", detail: ev.text, tone: "danger", glyph: "alert" };
    case "overlay":
      return {
        label: parsed.label,
        detail: parsed.detail,
        tone: "info",
        glyph: parsed.glyph,
      };
    case "speak":
      return {
        label: "Spoke",
        detail: (ev.action || "").replace(/^speak\s*/, "").replace(/^text=/, "") || ev.text,
        tone: "info",
        glyph: "volume",
      };
    case "verify":
    case "verification": {
      const verified = verificationStatus(ev);
      if (verified === null) {
        return {
          label: "Verification update",
          detail: ev.text || "Verification status update.",
          tone: "info",
          glyph: "sparkle",
        };
      }
      return verified
        ? {
            label: "Task verified",
            detail: ev.text || "Result confirmed from the screen.",
            tone: "done",
            glyph: "check",
          }
        : {
            label: "Not verified",
            detail: ev.text || "The result could not be confirmed.",
            tone: "warn",
            glyph: "alert",
          };
    }
    case "verify-error":
      return {
        label: "Verifier error",
        detail: ev.text || "The verifier could not check the result.",
        tone: "danger",
        glyph: "alert",
      };
    case "unverified":
      return {
        label: "Not verified",
        detail: ev.text || "The result could not be confirmed.",
        tone: "warn",
        glyph: "alert",
      };
    case "planner-done":
      if (context?.blocked) {
        return {
          label: "Planner stopped — not completed",
          detail: ev.text || "The planner stopped without executing the requested result.",
          tone: "warn",
          glyph: "alert",
        };
      }
      if (context?.demo) {
        return {
          label: "Plan complete (demo only)",
          detail: ev.text || "Offline mock planner — not verified.",
          tone: "warn",
          glyph: "alert",
        };
      }
      return { label: "Plan complete", detail: "No further actions needed.", tone: "done", glyph: "check" };
    case "repeat-limit":
      return { label: "Stopped a loop", detail: ev.text, tone: "warn", glyph: "pause" };
    case "deadline":
      return { label: "Time limit reached", detail: ev.text, tone: "warn", glyph: "timer" };
    case "max-steps":
      return { label: "Step limit reached", detail: ev.text, tone: "warn", glyph: "flag" };
    case "provider-timeout":
      return { label: "Model timed out", detail: ev.text, tone: "danger", glyph: "timer" };
    case "usage-limit":
      return { label: "Usage budget reached", detail: ev.text, tone: "warn", glyph: "timer" };
    case "no-frame":
      return { label: "No screen frames", detail: ev.text, tone: "danger", glyph: "alert" };
    case "stopped":
      return { label: "Stopped", detail: ev.text || "Stopped by you.", tone: "paused", glyph: "square" };
    case "takeover":
      return {
        label: "You took control",
        detail: "Paused so the desktop stays yours.",
        tone: "paused",
        glyph: "hand",
      };
    case "steer":
      return { label: "Steered", detail: ev.text, tone: "user", glyph: "steer" };
    case "instant":
      return {
        label: "Instant command",
        detail: ev.text || "Matched locally — no model call.",
        tone: "info",
        glyph: "sparkle",
      };
    case "dry-run":
      return {
        label: "Dry-run preview",
        detail: ev.action || ev.text,
        tone: "info",
        glyph: "eye",
      };
    case "guide-refused":
      return {
        label: "Guide mode — not acted",
        detail: ev.text || "Guide only points, draws and speaks.",
        tone: "paused",
        glyph: "hand",
      };
    default:
      return {
        label: titleCase((ev.kind || "update").replace(/[-_]/g, " ")),
        detail: ev.text || ev.action,
        tone: "info",
        glyph: "sparkle",
      };
  }
}

export const CONTROL_MODES = [
  { id: "drive", label: "Drive", hint: "Acts on your desktop with real mouse and keyboard input." },
  { id: "dry-run", label: "Dry-run", hint: "Previews the plan and actions without sending desktop input." },
  { id: "guide", label: "Guide", hint: "Points, circles and speaks only — never clicks or types." },
] as const;

export function modeLabel(mode: string): string {
  return CONTROL_MODES.find((m) => m.id === mode)?.label || mode;
}

export interface OrbMode {
  mode: "idle" | "running" | "listening" | "paused";
  title: string;
  subtitle: string;
  caption: string;
}

export function orbMode(state: SessionState, turns: Turn[]): OrbMode {
  const active = [...turns].reverse().find((t) => t.status === "running");
  if (state.sessionState === "paused-by-user") {
    return {
      mode: "paused",
      title: "You have control",
      subtitle: "OpenSkydive paused when you touched the pointer. It will pick up once you let go.",
      caption: "Takeover pause",
    };
  }
  if (state.listening) {
    return {
      mode: "listening",
      title: "Listening",
      subtitle: active
        ? "Listening while the current task is in motion."
        : "Speak naturally — your words become the next instruction.",
      caption: "Voice channel open",
    };
  }
  if (state.running) {
    const last = active?.events[active.events.length - 1];
    const doing = last ? presentEvent(last).label.toLowerCase() : "reading the screen";
    const modePrefix =
      state.mode === "dry-run"
        ? "Dry-run preview — no input is sent. "
        : state.mode === "guide"
          ? "Guide mode — pointing and drawing only. "
          : "";
    return {
      mode: "running",
      title: "In flight",
      subtitle: `${modePrefix}Working on it — ${doing}. Watch the flight log fill in live.`,
      caption: state.mode === "drive" ? "Agent active" : modeLabel(state.mode),
    };
  }
  return {
    mode: "idle",
    title: "Standing by",
    subtitle:
      state.mode === "dry-run"
        ? "Dry-run mode: I plan and preview every action without touching your desktop."
        : state.mode === "guide"
          ? "Guide mode: I explain, point and draw — you stay in control of every click."
          : "Tell OpenSkydive what to do. It watches the screen, plans the moves, and shows every step here.",
    caption: state.mode === "drive" ? "At your service" : modeLabel(state.mode),
  };
}

export function providerLabel(provider: string): string {
  const map: Record<string, string> = {
    "planned-hybrid": "Planned",
    "planned": "Planned",
    "openai-compatible": "Chat model",
    "d1-omni": "d1-Omni",
    "dexter": "Dexter",
    "mock": "Mock planner (offline)",
    "hybrid": "Hybrid",
    "fallback": "Fallback",
    "realtime-audio": "Realtime audio",
  };
  return map[provider] || titleCase(provider.replace(/[-_]/g, " "));
}

export function componentStatusLabel(value: string): string {
  if (!value) return "off";
  return value;
}

const MODEL_DISPLAY_NAMES: Record<string, string> = {
  "deepseek-v4.1-flash": "DeepSeek V4.1 Flash 1214",
};

export function modelDisplayName(model: string): string {
  return model
    .split(" + ")
    .map((part) => MODEL_DISPLAY_NAMES[part.trim()] || part.trim())
    .join(" + ");
}

export function plannerProviderLabel(state: SessionState): string {
  if (state.isMock || state.provider === "mock") return "Mock planner";
  if (
    state.provider === "openai-compatible" &&
    /deepseek-v4\.1-flash/i.test(state.model || "")
  ) {
    return "OpenCode Go";
  }
  return providerLabel(state.provider);
}

export type CursorPhase =
  | "idle"
  | "listening"
  | "thinking"
  | "working"
  | "paused"
  | "error"
  | "done";

export interface CursorPhaseInfo {
  phase: CursorPhase;
  label: string;
  detail: string;
}

export function cursorPhase(state: SessionState, turns: Turn[]): CursorPhaseInfo {
  if (state.sessionState === "paused-by-user") {
    return { phase: "paused", label: "Paused", detail: "You have control" };
  }
  if (state.listening) {
    return {
      phase: "listening",
      label: "Listening",
      detail: state.listeningActive ? "Rings follow your voice" : "Voice channel open",
    };
  }
  if (state.running) {
    const active = [...turns].reverse().find((t) => t.status === "running");
    const events = active?.events ?? [];
    if (events.length === 0) {
      return { phase: "thinking", label: "Thinking", detail: "Reading the screen" };
    }
    const last = events[events.length - 1];
    const doing = presentEvent(last).label.toLowerCase();
    return { phase: "working", label: "Working", detail: doing };
  }
  const latest = turns.length ? turns[turns.length - 1] : null;
  if (latest?.status === "error" || latest?.status === "blocked") {
    return { phase: "error", label: "Error", detail: "Something needs attention" };
  }
  if (latest && verificationFailed(latest)) {
    return {
      phase: "error",
      label: latest.verificationError ? "Verification failed" : "Not verified",
      detail: latest.verificationReason || "Completion was not confirmed",
    };
  }
  if (latest?.status === "stopped") {
    if (latest.stoppedBy === "takeover") {
      return { phase: "paused", label: "Paused", detail: "Paused by you" };
    }
    return { phase: "paused", label: "Paused", detail: "Stopped for you" };
  }
  if (latest?.status === "done") {
    return { phase: "done", label: "Done", detail: "Last task finished" };
  }
  const mock = state.isMock || state.provider === "mock";
  return {
    phase: "idle",
    label: "Standing by",
    detail:
      mock
        ? "Mock planner — open Settings to configure OpenCode Go"
        : state.mode === "dry-run"
          ? "Dry-run ready"
          : state.mode === "guide"
            ? "Guide ready"
            : "Waiting for you",
  };
}

export function sttShort(state: SessionState): string {
  if (!state.speechInputAvailable) return "unavailable";
  switch ((state.sttBackend || "").toLowerCase()) {
    case "hex":
      return "Hex";
    case "whisper":
      return "Whisper";
    case "auto":
      return "Auto";
    default:
      return state.sttBackend || "voice";
  }
}

export function voicePanelState(state: SessionState): {
  label: string;
  hint: string;
  unavailable: boolean;
} {
  if (!state.speechInputAvailable) {
    return {
      label: "Voice unavailable",
      hint: state.speechInput || "Configure a recorder/STT in Settings",
      unavailable: true,
    };
  }
  const shortcutReason = state.globalShortcutReason;
  const shortcutOk = state.globalShortcut !== "unavailable";
  const shortcutHint = shortcutOk
    ? `Ctrl+Space to ${state.listeningActive ? "stop" : "start"}`
    : "Click Listen (Ctrl+Space works in this page only)";
  if (state.listeningActive) {
    return {
      label: `Listening — ${sttShort(state)} ${state.sttState || "listening"}`,
      hint: shortcutHint,
      unavailable: false,
    };
  }
  if (state.listening) {
    return {
      label: `Listening now · ${sttShort(state)} ${state.sttState || "listening"}`,
      hint: shortcutHint,
      unavailable: false,
    };
  }
  const shortcutDetail = shortcutReason ? ` · global shortcut unavailable: ${shortcutReason}` : "";
  return {
    label: `Voice ready · ${sttShort(state)} ${state.sttState || "idle"}`,
    hint: shortcutHint + shortcutDetail,
    unavailable: false,
  };
}

export function backendLabel(backend: string): string {
  const map: Record<string, string> = {
    x11: "X11 desktop",
    synthetic: "Synthetic",
    wayland: "Wayland",
    portal: "Portal",
  };
  return map[backend] || titleCase(backend);
}

export function modelTone(kind: string): Tone | "muted" {
  switch (kind) {
    case "loaded":
      return "done";
    case "loading":
    case "memory-unloaded":
      return "warn";
    case "blocked":
      return "danger";
    case "mock":
      return "warn";
    default:
      return "muted";
  }
}

export function verificationFailed(turn: Turn): boolean {
  if (turn.verificationError) return true;
  if (turn.stoppedBy === "unverified") return true;
  if (turn.verified === false) return true;
  return turn.events.some(
    (e) => e.kind === "verify-error" || e.kind === "unverified",
  );
}

export function turnStatusLabel(turn: Turn): string {
  if (turn.status === "done" && verificationFailed(turn)) {
    return turn.verificationError ? "Verification failed" : "Not verified";
  }
  switch (turn.status) {
    case "running":
      return "Working";
    case "done":
      return "Complete";
    case "stopped":
      if (turn.stoppedBy === "takeover") return "Paused by you";
      if (verificationFailed(turn)) {
        return turn.verificationError ? "Verification failed" : "Not verified";
      }
      return "Stopped";
    case "error":
      return "Error";
    case "blocked":
      return turn.demo ? "Demo · not verified" : "Not completed";
  }
}

export function modelShort(state: SessionState): string {
  if (state.isMock || state.provider === "mock") return "Mock (offline)";
  if (state.model) return modelDisplayName(state.model);
  if (state.provider) return providerLabel(state.provider);
  return "—";
}
