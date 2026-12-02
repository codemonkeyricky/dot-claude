// Node-safe, no side effects at import. DNS-rebinding guard: the server only answers requests whose
// Host header names the loopback address it is bound to (127.0.0.1, localhost or [::1]) on its port.
// In opt-in LAN mode the caller also passes extra names (this machine's hostname and LAN IPv4
// addresses); each is accepted bare or with ":<port>" on that same port, and nothing else.
import { hostname, networkInterfaces } from "node:os";

export function isAllowedHost(host: string | undefined, port: number, extra: string[] = []): boolean {
  if (typeof host !== "string") return false;
  const h = host.toLowerCase();
  if (h === `127.0.0.1:${port}` || h === `localhost:${port}` || h === `[::1]:${port}`) return true;
  for (const name of extra) {
    const n = name.toLowerCase();
    if (h === n || h === `${n}:${port}`) return true;
  }
  return false;
}

// This machine's hostname plus every non-internal IPv4 address, lower-cased and de-duplicated.
// Computed only when called (not at import time).
export function lanNames(): string[] {
  const names = new Set<string>();
  const name = hostname().toLowerCase();
  if (name) names.add(name);
  for (const infos of Object.values(networkInterfaces())) {
    for (const info of infos ?? []) {
      const v4 = info.family === "IPv4" || (info.family as unknown) === 4;
      if (v4 && !info.internal && info.address) names.add(info.address.toLowerCase());
    }
  }
  return [...names];
}
