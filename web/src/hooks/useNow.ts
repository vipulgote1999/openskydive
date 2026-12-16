import { useEffect, useState } from "react";

/** Re-render on an interval while `active` so live timers / orb phases tick. */
export function useNow(active: boolean, intervalMs = 120): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [active, intervalMs]);
  return now;
}
