// Pure module (no DOM): number formatting for the /live Bash stats.

// A duration for the session chip and the per-session Bash list: 45 s, 12 min, 4.1 h.
export function fmtBashMs(ms: number): string {
  const sec = Math.max(0, ms / 1000);
  if (sec < 60) return `${Math.round(sec)} s`;
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  return `${(sec / 3600).toFixed(1)} h`;
}
