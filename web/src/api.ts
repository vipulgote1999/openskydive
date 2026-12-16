import type { SafeSettings, SettingsPayload, Snapshot } from "./types";

/** HTTP error surfaced by the local controller API. */
export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  });
  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    // fall through to error below
  }
  if (!res.ok) {
    const message =
      typeof data === "object" && data && "error" in data
        ? String((data as { error: unknown }).error)
        : `Request failed (${res.status})`;
    throw new ApiError(message, res.status);
  }
  return data as T;
}

export function getSnapshot(): Promise<Snapshot> {
  return request<Snapshot>("/api/snapshot");
}

export function postRun(instruction: string): Promise<{ ok: boolean; snapshot: Snapshot }> {
  return request("/api/run", {
    method: "POST",
    body: JSON.stringify({ instruction }),
  });
}

export function postSteer(text: string): Promise<{ ok: boolean }> {
  return request("/api/steer", {
    method: "POST",
    body: JSON.stringify({ text }),
  });
}

export function postStop(): Promise<{ ok: boolean; snapshot: Snapshot }> {
  return request("/api/stop", { method: "POST", body: "{}" });
}

export function postSpeed(value: number): Promise<{ ok: boolean; speed: number }> {
  return request("/api/speed", {
    method: "POST",
    body: JSON.stringify({ value }),
  });
}

export function postMode(mode: string): Promise<{ ok: boolean; mode: string }> {
  return request("/api/mode", {
    method: "POST",
    body: JSON.stringify({ mode }),
  });
}

export function postConfirm(requestId: string, approve: boolean): Promise<{ ok: boolean }> {
  return request("/api/confirm", {
    method: "POST",
    body: JSON.stringify({ requestId, approve }),
  });
}

export function postListen(
  enabled?: boolean,
): Promise<{ ok: boolean; listening: boolean; state: Snapshot["state"]; snapshot: Snapshot }> {
  return request("/api/listen", {
    method: "POST",
    body: JSON.stringify(enabled === undefined ? {} : { enabled }),
  });
}

export function getSettings(): Promise<SafeSettings> {
  return request<SafeSettings>("/api/settings");
}

export function postSettings(
  payload: SettingsPayload,
): Promise<{ ok: boolean; settings: SafeSettings; state: Snapshot["state"]; snapshot: Snapshot }> {
  return request("/api/settings", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postModels(payload: {
  base_url?: string;
  api_key?: string;
  provider_preset?: string;
}): Promise<{
  ok: boolean;
  models: string[];
  fallback: boolean;
  error: string | null;
  defaultModel?: string;
  defaultModelLabel?: string;
  modelMetadata?: Record<string, { label?: string; vision?: boolean; note?: string }>;
}> {
  return request("/api/models", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postDexterTest(payload: { url?: string }): Promise<{
  ok: boolean;
  reachable: boolean;
  status?: string;
  error?: string;
  modelStatus?: string | null;
  modelKind?: string;
}> {
  return request("/api/dexter/test", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postQuit(): Promise<{ ok: boolean }> {
  return request("/api/quit", { method: "POST", body: "{}" });
}
