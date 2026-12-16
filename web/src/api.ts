import type { Snapshot } from "./types";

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

export function postQuit(): Promise<{ ok: boolean }> {
  return request("/api/quit", { method: "POST", body: "{}" });
}
