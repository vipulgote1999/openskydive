import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  getSnapshot,
  postConfirm,
  postListen,
  postMode,
  postQuit,
  postRun,
  postSpeed,
  postSteer,
  postStop,
} from "../api";
import type { ConfirmRequest, SessionEvent, SessionState, Snapshot, Turn } from "../types";

const EMPTY_STATE: SessionState = {
  running: false,
  sessionState: null,
  mode: "drive",
  listening: false,
  listeningActive: false,
  listeningLevel: null,
  listenMode: "off",
  globalShortcut: "off",
  globalShortcutAvailable: false,
  globalShortcutReason: null,
  speed: 1,
  provider: "…",
  backend: "…",
  model: null,
  modelStatus: null,
  modelKind: "",
  isMock: false,
  mockBlocked: false,
  allowMock: false,
  hasApiKey: false,
  verifier: "off",
  decider: "off",
  speechInput: "Checking voice…",
  speechInputAvailable: false,
  sttBackend: "unavailable",
  sttMode: "auto",
  sttState: "idle",
  sttRecorder: null,
  speechOutput: "",
  streamPreferred: true,
  reasoningEffort: "none",
  usage: null,
  now: Date.now() / 1000,
};

export interface SkydiveApi {
  turns: Turn[];
  state: SessionState;
  pendingConfirm: ConfirmRequest | null;
  connected: boolean;
  loaded: boolean;
  error: string | null;
  clearError: () => void;
  run: (instruction: string) => Promise<boolean>;
  steer: (text: string) => Promise<boolean>;
  stop: () => Promise<void>;
  setSpeed: (value: number) => Promise<void>;
  setMode: (mode: string) => Promise<void>;
  setListening: (enabled?: boolean) => Promise<boolean>;
  applyExternalState: (next: SessionState) => void;
  decideConfirm: (requestId: string, approve: boolean) => Promise<void>;
  quit: () => Promise<void>;
}

export function useSkydive(): SkydiveApi {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [state, setState] = useState<SessionState>(EMPTY_STATE);
  const [pendingConfirm, setPendingConfirm] = useState<ConfirmRequest | null>(null);
  const [connected, setConnected] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const speedTimer = useRef<number | null>(null);
  const aliveRef = useRef(true);
  const modeAppliedRef = useRef<string>(EMPTY_STATE.mode);
  const modeTargetRef = useRef<string>(EMPTY_STATE.mode);
  const modeInFlightRef = useRef(false);
  const modePromiseRef = useRef<Promise<void> | null>(null);

  const applySnapshot = useCallback((snap: Snapshot, opts?: { preservePendingConfirm?: boolean }) => {
    if (snap && Array.isArray(snap.turns)) setTurns(snap.turns);
    if (snap?.state) {
      setState(snap.state);
      if (typeof snap.state.mode === "string") {
        modeAppliedRef.current = snap.state.mode;
        if (!modeInFlightRef.current) modeTargetRef.current = snap.state.mode;
      }
    }
    if ("pendingConfirm" in snap && !opts?.preservePendingConfirm) {
      setPendingConfirm(snap.pendingConfirm ?? null);
    }
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      if (speedTimer.current !== null) {
        window.clearTimeout(speedTimer.current);
        speedTimer.current = null;
      }
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    getSnapshot()
      .then((snap) => {
        if (cancelled) return;
        applySnapshot(snap);
        setLoaded(true);
      })
      .catch(() => {
        if (!cancelled) setLoaded(true);
      });

    const source = new EventSource("/api/events");
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);

    const handle = (type: string, raw: MessageEvent) => {
      let payload: any;
      try {
        payload = JSON.parse(raw.data);
      } catch {
        return;
      }
      if (type === "snapshot" || payload?.type === "snapshot") {
        applySnapshot(payload as Snapshot);
        setConnected(true);
        setLoaded(true);
        return;
      }
      const kind = type || payload?.type;
      if (kind === "event") {
        const { turnId, event } = payload as { turnId: string | null; event: SessionEvent };
        if (!turnId) return;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId && !t.events.some((e) => sameEvent(e, event))
              ? { ...t, events: [...t.events, event] }
              : t,
          ),
        );
      } else if (kind === "turn_started") {
        applySnapshot(payload.snapshot);
      } else if (kind === "turn_finished") {
        applySnapshot(payload.snapshot);
      } else if (kind === "state") {
        if (payload.state) {
          setState(payload.state);
          if (typeof payload.state.mode === "string") {
            modeAppliedRef.current = payload.state.mode;
            if (!modeInFlightRef.current) modeTargetRef.current = payload.state.mode;
          }
        }
      } else if (kind === "confirm_request") {
        setPendingConfirm(payload.request ?? null);
      } else if (kind === "confirm_resolved") {
        setPendingConfirm((prev) =>
          prev && prev.id === payload.requestId ? null : prev,
        );
      } else if (kind === "shutdown") {
        setConnected(false);
      }
    };

    const types = ["snapshot", "event", "turn_started", "turn_finished", "state",
      "confirm_request", "confirm_resolved", "shutdown"];
    const listeners: Array<[string, (ev: MessageEvent) => void]> = types.map((t) => {
      const fn = (ev: MessageEvent) => handle(t, ev);
      source.addEventListener(t, fn as EventListener);
      return [t, fn];
    });

    return () => {
      cancelled = true;
      for (const [t, fn] of listeners) source.removeEventListener(t, fn as EventListener);
      source.onopen = null;
      source.onerror = null;
      source.close();
    };
  }, [applySnapshot]);

  const run = useCallback(async (instruction: string) => {
    const text = instruction.trim();
    if (!text) return false;
    try {
      setError(null);
      const res = await postRun(text);
      // POST /api/run can race with SSE confirm_request; do not let a stale
      // null pendingConfirm in this response wipe a live approval card.
      if (res?.snapshot) applySnapshot(res.snapshot, { preservePendingConfirm: true });
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    }
  }, [applySnapshot]);

  const steer = useCallback(async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return false;
    try {
      setError(null);
      await postSteer(trimmed);
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    }
  }, []);

  const stop = useCallback(async () => {
    try {
      const res = await postStop();
      if (res?.snapshot) applySnapshot(res.snapshot);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [applySnapshot]);

  const setSpeed = useCallback(async (value: number) => {
    setState((s) => ({ ...s, speed: value }));
    if (speedTimer.current !== null) window.clearTimeout(speedTimer.current);
    speedTimer.current = window.setTimeout(() => {
      speedTimer.current = null;
      postSpeed(value)
        .then(() => {
          if (aliveRef.current) setError(null);
        })
        .catch((err) => {
          if (aliveRef.current) setError(err instanceof Error ? err.message : String(err));
        });
    }, 120);
  }, []);

  const setMode = useCallback((mode: string): Promise<void> => {
    if (modeInFlightRef.current) {
      modeTargetRef.current = mode;
      return modePromiseRef.current ?? Promise.resolve();
    }
    if (mode === modeAppliedRef.current) return Promise.resolve();
    modeTargetRef.current = mode;
    modeInFlightRef.current = true;
    const run = (async () => {
      try {
        while (modeTargetRef.current !== modeAppliedRef.current) {
          const target = modeTargetRef.current;
          try {
            setError(null);
            const res = await postMode(target);
            const applied = typeof res?.mode === "string" ? res.mode : target;
            modeAppliedRef.current = applied;
            if (target === modeTargetRef.current) {
              modeTargetRef.current = applied;
              if (aliveRef.current) setState((s) => ({ ...s, mode: applied }));
            }
          } catch (err) {
            if (aliveRef.current) {
              setError(err instanceof Error ? err.message : String(err));
            }
            if (modeTargetRef.current === target) {
              modeTargetRef.current = modeAppliedRef.current;
              break;
            }
          }
        }
      } finally {
        modeInFlightRef.current = false;
        modePromiseRef.current = null;
      }
    })();
    modePromiseRef.current = run;
    return run;
  }, []);

  const applyExternalState = useCallback((next: SessionState) => {
    if (!next) return;
    setState((prev) => ({ ...prev, ...next }));
    if (typeof next.mode === "string") {
      modeAppliedRef.current = next.mode;
      if (!modeInFlightRef.current) modeTargetRef.current = next.mode;
    }
  }, []);

  const setListening = useCallback(async (enabled?: boolean): Promise<boolean> => {
    try {
      setError(null);
      const res = await postListen(enabled);
      if (res?.state) applyExternalState(res.state);
      if (res?.snapshot) applySnapshot(res.snapshot);
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    }
  }, [applyExternalState, applySnapshot]);

  const decideConfirm = useCallback(async (requestId: string, approve: boolean) => {
    try {
      setError(null);
      await postConfirm(requestId, approve);
      setPendingConfirm((prev) => (prev && prev.id === requestId ? null : prev));
    } catch (err) {
      // Server-side timeout can resolve the request just before the browser
      // countdown hits 0. That 409 is benign: SSE confirm_resolved clears the
      // card, so don't surface an error banner.
      if (
        err instanceof ApiError &&
        err.status === 409 &&
        /no approval is pending/i.test(err.message)
      ) {
        return;
      }
      setError(err instanceof Error ? err.message : String(err));
      throw err;
    }
  }, []);

  const quit = useCallback(async () => {
    try {
      await postQuit();
    } catch {
      /* server may close the connection immediately */
    }
  }, []);

  const clearError = useCallback(() => setError(null), []);

  return {
    turns,
    state,
    pendingConfirm,
    connected,
    loaded,
    error,
    clearError,
    run,
    steer,
    stop,
    setSpeed,
    setMode,
    setListening,
    applyExternalState,
    decideConfirm,
    quit,
  };
}

function stableSerialize(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value) ?? String(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map(stableSerialize).join(",")}]`;
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return `{${keys
    .map((key) => `${JSON.stringify(key)}:${stableSerialize(obj[key])}`)
    .join(",")}}`;
}

function sameEvent(a: SessionEvent, b: SessionEvent): boolean {
  return (
    a.kind === b.kind &&
    a.ts === b.ts &&
    a.action === b.action &&
    a.text === b.text &&
    stableSerialize(a.args ?? null) === stableSerialize(b.args ?? null)
  );
}
