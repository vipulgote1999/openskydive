import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
} from "react";
import type { SessionEvent, SessionState, Turn } from "../types";
import {
  formatElapsed,
  formatTime,
  presentEvent,
  turnStatusLabel,
  verificationFailed,
  type Tone,
} from "../format";
import { ActionGlyph, AlertIcon, BrandGlyph, CheckIcon, PauseIcon } from "../icons";
import { useNow } from "../hooks/useNow";

const OVERVIEW = [
  {
    id: "talk",
    title: "Talk",
    body: "Click Listen, press Ctrl+Space, or type below. Voice runs on local Hex Parakeet STT.",
  },
  {
    id: "sees",
    title: "It sees",
    body: "Fresh frames only when things change. No frame retention by default.",
  },
  {
    id: "acts",
    title: "It acts",
    body: "OpenCode Go plans with Dexter grounding — one verified move at a time.",
  },
  {
    id: "charge",
    title: "You stay in charge",
    body: "It asks before it sends, deletes, or acts somewhere irreversible. Esc Esc hands control back.",
  },
] as const;

const STARTERS = [
  {
    label: "Open Calculator and add 123 + 456",
    hint: "desktop app",
  },
  {
    label: "Click the Inbox and open the ski trip email",
    hint: "browser flow",
  },
  {
    label: "Circle the Save button on screen",
    hint: "overlay",
  },
  {
    label: "Type “hello from OpenSkydive” in a new document",
    hint: "typing",
  },
];

const THINK_PHRASES = [
  "Reading the screen",
  "Planning the next move",
  "Checking what changed",
  "Choosing where to act",
];

interface FlightLogProps {
  turns: Turn[];
  state: SessionState;
  onPickPrompt: (text: string) => void;
  onOpenSettings: () => void;
}

export function FlightLog({ turns, state, onPickPrompt, onOpenSettings }: FlightLogProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const prevKeyRef = useRef("");
  const [atBottom, setAtBottom] = useState(true);
  const [unread, setUnread] = useState(0);

  const contentKey = useMemo(
    () =>
      turns
        .map((t) => `${t.id}:${t.status}:${t.events.length}`)
        .join("|"),
    [turns],
  );

  const scrollToLive = (smooth = true) => {
    const el = scrollRef.current;
    if (!el) return;
    const reduce = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth && !reduce ? "smooth" : "auto" });
    stickRef.current = true;
    setAtBottom(true);
    setUnread(0);
  };

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (!prevKeyRef.current) {
      prevKeyRef.current = contentKey;
      if (turns.length) {
        el.scrollTop = el.scrollHeight;
      }
      return;
    }
    if (contentKey === prevKeyRef.current) return;
    prevKeyRef.current = contentKey;
    if (stickRef.current) {
      el.scrollTop = el.scrollHeight;
    } else {
      setUnread((n) => n + 1);
    }
  }, [contentKey, turns.length]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const onScroll = () => {
      const near = el.scrollHeight - el.scrollTop - el.clientHeight < 72;
      setAtBottom(near);
      if (near) {
        stickRef.current = true;
        setUnread(0);
      } else {
        stickRef.current = false;
      }
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, []);

  const isEmpty = turns.length === 0;

  return (
    <div className="flight">
      <div className="flight__head">
        <div>
          <h2 className="flight__title">Flight log</h2>
          <p className="flight__sub">
            {state.running ? "Every move appears here as it happens." : "Conversation and actions, in order."}
          </p>
        </div>
        <div className="flight__meta">
          {turns.length > 0 && (
            <span className="flight__count">
              {turns.length} {turns.length === 1 ? "turn" : "turns"}
            </span>
          )}
          <span className={`liveBadge ${state.running ? "liveBadge--on" : ""}`}>
            <span className="liveBadge__dot" aria-hidden="true" />
            {state.running ? "Streaming" : "Live ready"}
          </span>
        </div>
      </div>

      {state.isMock && (
        <div
          className={`mockBanner ${state.mockBlocked ? "mockBanner--blocked" : "mockBanner--demo"}`}
          role="status"
          aria-live="polite"
        >
          <div className="mockBanner__text">
            <strong>
              {state.mockBlocked
                ? "No real planner configured — running on mock is blocked"
                : "Offline mock planner (demo) — results are not verified"}
            </strong>
            <span>
              {state.mockBlocked
                ? (state.hasApiKey
                  ? "A saved API key was detected; open Settings and save a real backend/model to enable tasks."
                  : "Open Settings and add an OpenCode Go API key (default: DeepSeek V4.1 Flash 1214) or configure Dexter / an OpenAI-compatible backend.")
                : "Mock runs simulate actions and are never reported as verified completions."}
            </span>
          </div>
          <button type="button" className="mockBanner__btn" onClick={onOpenSettings}>
            Open Settings
          </button>
        </div>
      )}

      <div
        className="flight__scroll"
        ref={scrollRef}
        tabIndex={0}
        aria-label="Conversation and action log"
        role="log"
        aria-live="polite"
        aria-relevant="additions"
        aria-busy={state.running}
      >
        {isEmpty ? (
          <EmptyState onPickPrompt={onPickPrompt} />
        ) : (
          <div className="turns">
            {turns.map((turn, i) => (
              <TurnBlock key={turn.id} turn={turn} index={i} onOpenSettings={onOpenSettings} />
            ))}
          </div>
        )}
      </div>

      {!atBottom && !isEmpty && (
        <button type="button" className="followPill" onClick={() => scrollToLive(true)}>
          <span className="followPill__dot" aria-hidden="true" />
          Jump to live
          {unread > 0 && <span className="followPill__count">{unread}</span>}
        </button>
      )}
    </div>
  );
}

function EmptyState({ onPickPrompt }: { onPickPrompt: (text: string) => void }) {
  return (
    <div className="empty">
      <div className="empty__art" aria-hidden="true">
        <span className="empty__halo" />
        <span className="empty__orbit empty__orbit--one" />
        <span className="empty__orbit empty__orbit--two" />
        <span className="empty__spark empty__spark--a" />
        <span className="empty__spark empty__spark--b" />
        <span className="empty__mark">
          <BrandGlyph size={72} />
        </span>
      </div>
      <div className="empty__copy">
        <h2>What should we get done?</h2>
        <p>
          OpenSkydive watches your desktop, plans the steps, and shows you every move as it happens.
          You keep the wheel — interrupt any time.
        </p>
      </div>
      <div className="starters" role="group" aria-label="Starter instructions">
        {STARTERS.map((s, i) => (
          <button
            key={s.label}
            type="button"
            className="starter"
            style={{ "--i": i } as CSSProperties}
            onClick={() => onPickPrompt(s.label)}
          >
            <span className="starter__hint">{s.hint}</span>
            <span className="starter__label">{s.label}</span>
            <span className="starter__arrow" aria-hidden="true">↗</span>
          </button>
        ))}
      </div>
      <div className="onboarding" role="list" aria-label="How OpenSkydive works">
        {OVERVIEW.map((item) => (
          <div
            key={item.id}
            role="listitem"
            className={`onboarding__card onboarding__card--${item.id}`}
          >
            <span className="onboarding__title">{item.title}</span>
            <span className="onboarding__body">{item.body}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function TurnBlock({
  turn,
  index,
  onOpenSettings,
}: {
  turn: Turn;
  index: number;
  onOpenSettings: () => void;
}) {
  const verificationIssue =
    !turn.status.startsWith("running") && verificationFailed(turn);
  const verifierReason =
    turn.verificationReason ||
    turn.events.find((e) => e.kind === "verify-error")?.text ||
    "The verifier could not confirm that the task was completed.";
  const isAuthError = /\b(401|403)\b|forbidden|unauthorized/i.test(verifierReason);
  const active = turn.status === "running";
  const failedContext: false | { blocked?: boolean; demo?: boolean } =
    turn.status === "blocked"
      ? { blocked: true, demo: Boolean(turn.demo) }
      : turn.demo
        ? { demo: true }
        : false;
  const now = useNow(active, 150);
  const displayEvents = turn.events;
  const elapsed =
    turn.status === "running"
      ? (now - turn.startedAt * 1000) / 1000
      : turn.finishedAt
        ? turn.finishedAt - turn.startedAt
        : 0;

  return (
    <article
      className={`turn turn--${turn.status}`}
      style={{ "--turn-i": Math.min(index, 5) } as CSSProperties}
      aria-label={`Turn ${index + 1}`}
    >
      <div className="promptRow">
        <div className="promptBubble">
          {turn.inputMode === "voice" && <span className="promptBubble__voice" aria-label="voice instruction">◉</span>}
          <span>{turn.instruction}</span>
        </div>
        <div className="promptMeta">
          <span>{formatTime(turn.startedAt)}</span>
          {turn.inputMode === "voice" && <span>voice</span>}
        </div>
      </div>

      <div className="response">
        <div className="response__byline">
          <span className="miniAvatar" aria-hidden="true">
            <BrandGlyph size={18} />
          </span>
          <span className="response__name">OpenSkydive</span>
          <span className={`turnBadge turnBadge--${turn.status}`}>
            {turnStatusLabel(turn)}
            {active && <span className="turnBadge__dots" aria-hidden="true"><i /><i /><i /></span>}
          </span>
          {(active || turn.finishedAt) && (
            <span className="response__timer">{formatElapsed(elapsed)}</span>
          )}
        </div>

        {(displayEvents.length > 0 || active) && (
          <ol className="timeline">
            {displayEvents.map((ev, i) => (
              <TimelineItem
                key={`${ev.kind}-${ev.ts}-${i}`}
                ev={ev}
                index={i}
                context={failedContext || undefined}
              />
            ))}
            {active && (
              <li className="timeline__item timeline__item--thinking">
                <span className="timeline__rail" aria-hidden="true" />
                <span className="timeline__marker timeline__marker--thinking" aria-hidden="true">
                  <ThinkingSpinner />
                </span>
                <ThinkingLabel elapsed={elapsed} />
              </li>
            )}
          </ol>
        )}

        {verificationIssue && (
          <div className="verifierBanner" role="alert">
            <span className="verifierBanner__icon" aria-hidden="true">
              <AlertIcon size={17} />
            </span>
            <div className="verifierBanner__body">
              <strong>
                {turn.verificationError ? "Verification failed" : "Not verified"}
              </strong>
              <p>{verifierReason}</p>
              <p className="verifierBanner__hint">
                {isAuthError
                  ? "The verifier was rejected by the provider (authentication/access). Check the verifier API key and model in Settings."
                  : "Actions ran, but completion was not confirmed. Check the result on screen or adjust the verifier in Settings."}
              </p>
              <button
                type="button"
                className="verifierBanner__action"
                onClick={onOpenSettings}
              >
                Open Settings
              </button>
            </div>
          </div>
        )}

        {turn.status !== "running" && (
          <TurnReceipt turn={turn} elapsed={elapsed} />
        )}
      </div>
    </article>
  );
}

function TimelineItem({
  ev,
  index,
  context,
}: {
  ev: SessionEvent;
  index: number;
  context?: { blocked?: boolean; demo?: boolean };
}) {
  const pres = presentEvent(ev, context);
  if (ev.kind === "steer") {
    return (
      <li className="timeline__item timeline__item--steer" style={{ "--i": index } as CSSProperties}>
        <div className="steerRow">
          <span className="steerRow__tag">You steered</span>
          <span className="steerRow__text">{ev.text || pres.detail}</span>
        </div>
      </li>
    );
  }
  return (
    <li
      className={`timeline__item tone-${pres.tone}`}
      style={{ "--i": Math.min(index, 8) } as CSSProperties}
    >
      <span className="timeline__rail" aria-hidden="true" />
      <span className="timeline__marker" aria-hidden="true">
        <ActionGlyph name={pres.glyph} size={15} />
      </span>
      <div className="timeline__body">
        <div className="timeline__head">
          <span className="timeline__label">{pres.label}</span>
          {pres.meta && <span className="timeline__meta">{pres.meta}</span>}
          <time className="timeline__time" dateTime={new Date(ev.ts * 1000).toISOString()}>
            {formatTime(ev.ts)}
          </time>
        </div>
        {pres.detail && <code className="timeline__detail">{pres.detail}</code>}
      </div>
    </li>
  );
}

function ThinkingSpinner() {
  return (
    <span className="thinkSpin">
      <span />
      <span />
    </span>
  );
}

function ThinkingLabel({ elapsed }: { elapsed: number }) {
  const [phase, setPhase] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => {
      setPhase((p) => (p + 1) % THINK_PHRASES.length);
    }, 2400);
    return () => window.clearInterval(id);
  }, []);
  return (
    <div className="thinkingLabel">
      <span className="shimmer" key={phase}>
        {THINK_PHRASES[phase]}
      </span>
      <span className="thinkingLabel__ellipsis" aria-hidden="true">
        <i /><i /><i />
      </span>
      <span className="thinkingLabel__time">{formatElapsed(elapsed)}</span>
    </div>
  );
}

function TurnReceipt({ turn, elapsed }: { turn: Turn; elapsed: number }) {
  let tone: Tone = "done";
  let icon = <CheckIcon size={15} />;
  const verificationIssue = verificationFailed(turn);
  const hasFailures =
    turn.blocked.length > 0 ||
    turn.denied.length > 0 ||
    turn.events.some(
      (e) =>
        e.kind === "action-failed" ||
        e.kind === "error" ||
        e.kind === "provider-error" ||
        e.kind === "verify-error" ||
        e.kind === "unverified",
    );
  if (turn.status === "stopped" && verificationIssue) {
    tone = "danger";
    icon = <AlertIcon size={15} />;
  } else if (turn.status === "stopped") {
    tone = "paused";
    icon = <PauseIcon size={15} />;
  } else if (verificationIssue && turn.status === "done") {
    tone = "danger";
    icon = <AlertIcon size={15} />;
  } else if (turn.status === "error") {
    tone = "danger";
    icon = <AlertIcon size={15} />;
  } else if (turn.status === "blocked") {
    tone = turn.demo ? "warn" : "danger";
    icon = <AlertIcon size={15} />;
  } else if (turn.demo) {
    tone = "warn";
    icon = <AlertIcon size={15} />;
  } else if (hasFailures) {
    tone = "warn";
    icon = <AlertIcon size={15} />;
  }
  const summary =
    turn.summary ||
    (verificationIssue
      ? turn.verificationReason || "Not verified."
      : turn.status === "error"
        ? turn.error || "Something went wrong."
        : "Finished.");
  const actions =
    turn.status === "running"
      ? turn.events.filter((e) => ["executed", "overlay", "speak", "dry-run"].includes(e.kind)).length
      : turn.executed.length;
  const previews = turn.wouldExecute?.length ?? 0;
  const metaParts: string[] = [];
  if (actions > 0) metaParts.push(`${actions} ${actions === 1 ? "action" : "actions"}`);
  if (previews > 0) metaParts.push(`${previews} ${previews === 1 ? "preview" : "previews"}`);
  if (metaParts.length === 0) metaParts.push("0 actions");
  return (
    <div className={`receipt tone-${tone}`}>
      <span className="receipt__icon" aria-hidden="true">{icon}</span>
      <span className="receipt__text">{summary}</span>
      <span className="receipt__sep" aria-hidden="true">·</span>
      <span className="receipt__meta">
        {`${metaParts.join(" · ")} in ${formatElapsed(elapsed)}`}
      </span>
    </div>
  );
}
