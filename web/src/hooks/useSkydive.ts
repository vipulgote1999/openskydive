import { useCallback, useEffect, useRef, useState } from "react";
import { getSnapshot, postConfirm, postMode, postQuit, postRun, postSpeed, postSteer, postStop } from "../api";
import type { ConfirmRequest, SessionEvent, SessionState, Snapshot, Turn } from "../types";

const EMPTY_STATE: SessionState = {
  running: false,
  sessionState: null,
  mode: "drive",
  listening: false,
  listeningActive: false,
  listeningLevel: null,
  speed: 1,
  provider: "…",
  backend: "…",
  model: null,
  modelKind: "",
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

  const applySnapshot = useCallback((snap: Snapshot) => {
    if (snap && Array.isArray(snap.turns)) setTurns(snap.turns);
    if (snap?.state) setState(snap.state);
    if ("pendingConfirm" in snap) setPendingConfirm(snap.pendingConfirm ?? null);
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
        if (payload.state) setState(payload.state);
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
      source.close();
    };
  }, [applySnapshot]);

  const run = useCallback(async (instruction: string) => {
    const text = instruction.trim();
    if (!text) return false;
    try {
      setError(null);
      const res = await postRun(text);
      if (res?.snapshot) applySnapshot(res.snapshot);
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
    if (speedTimer.current) window.clearTimeout(speedTimer.current);
    speedTimer.current = window.setTimeout(() => {
      postSpeed(value)
        .then(() => setError(null))
        .catch((err) => setError(err instanceof Error ? err.message : String(err)));
    }, 120);
  }, []);

  const setMode = useCallback(async (mode: string) => {
    if (mode === state.mode) return;
    try {
      setError(null);
      await postMode(mode);
      setState((s) => ({ ...s, mode }));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [state.mode]);

  const decideConfirm = useCallback(async (requestId: string, approve: boolean) => {
    try {
      setError(null);
      await postConfirm(requestId, approve);
      setPendingConfirm((prev) => (prev && prev.id === requestId ? null : prev));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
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
    decideConfirm,
    quit,
  };
}

function sameEvent(a: SessionEvent, b: SessionEvent): boolean {
  return a.kind === b.kind && a.ts === b.ts && a.action === b.action && a.text === b.text;
}
