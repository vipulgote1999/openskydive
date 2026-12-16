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

export function presentEvent(ev: SessionEvent): EventPresentation {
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
        tone: "warn",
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
    "planned-hybrid": "Planned hybrid",
    "openai-compatible": "Chat model",
    "d1-omni": "d1-Omni",
    "dexter": "Dexter",
    "mock": "Mock planner",
    "hybrid": "Hybrid",
    "fallback": "Fallback",
    "realtime-audio": "Realtime audio",
  };
  return map[provider] || titleCase(provider.replace(/[-_]/g, " "));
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
    default:
      return "muted";
  }
}

export function turnStatusLabel(turn: Turn): string {
  switch (turn.status) {
    case "running":
      return "Working";
    case "done":
      return "Complete";
    case "stopped":
      return turn.stoppedBy === "takeover" ? "Paused by you" : "Stopped";
    case "error":
      return "Error";
  }
}

export function modelShort(state: SessionState): string {
  if (state.model) return state.model;
  return "Model idle";
}
