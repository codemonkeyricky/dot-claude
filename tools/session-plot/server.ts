import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { CODEX_DIR } from "./src/codex";
import { listSessions, parseSession, PROJECTS_DIR, SessionNotFoundError } from "./src/parse";
import { bundleClient, bundleLive } from "./src/bundle";
import { LiveIndex, type LiveUpdate } from "./src/live";
import { isAllowedHost, lanNames } from "./src/host";
import { isValidSessionId, readSessionTasks } from "./src/livetasks";

const here = dirname(fileURLToPath(import.meta.url));
const HOST = "127.0.0.1";
const envPort = Number(process.env.PORT);
const PORT = Number.isInteger(envPort) && envPort > 0 && envPort < 65536 ? envPort : 4395;
// Opt-in LAN mode (--lan or SESSION_PLOT_LAN=1). Off by default: bind loopback only.
const LAN = process.argv.includes("--lan") || process.env.SESSION_PLOT_LAN === "1";
const BIND = LAN ? "0.0.0.0" : HOST;
// Computed once at startup; empty when LAN mode is off.
const LAN_NAMES: string[] = LAN ? lanNames() : [];

const live = new LiveIndex(PROJECTS_DIR, CODEX_DIR);
console.log(
  `live index: first snapshot in ${live.firstSnapshotMs.toFixed(0)} ms ` +
    `(${live.sessionCount()} sessions, ${live.fileCount()} transcript files, last 7 d)`,
);

function send(res: ServerResponse, status: number, body: string, type: string): void {
  res.writeHead(status, { "content-type": type, "cache-control": "no-store" });
  res.end(body);
}

function sendJson(res: ServerResponse, status: number, value: unknown): void {
  send(res, status, JSON.stringify(value), "application/json; charset=utf-8");
}

let liveJs: Promise<string> | null = null;
let mainJs: Promise<string> | null = null;

function streamLive(req: IncomingMessage, res: ServerResponse): void {
  res.writeHead(200, {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache",
    connection: "keep-alive",
    "x-accel-buffering": "no",
  });
  const sendSnapshot = (json: string): void => {
    res.write(`event: snapshot\ndata: ${json}\n\n`);
  };
  sendSnapshot(JSON.stringify(live.snapshot()));

  const onUpdate = (u: LiveUpdate): void => {
    sendSnapshot(JSON.stringify(u.snapshot));
    if (u.changed.length > 0) {
      res.write(`event: changed\ndata: ${JSON.stringify({ sessionIds: u.changed })}\n\n`);
    }
  };
  live.on("update", onUpdate);
  const ping = setInterval(() => res.write(": ping\n\n"), 15_000);
  // res 'close' fires when the client disconnects (req 'close' fires early for GET requests).
  res.on("close", () => {
    clearInterval(ping);
    live.off("update", onUpdate);
  });
  res.flushHeaders();
}

const server = createServer(async (req: IncomingMessage, res: ServerResponse) => {
  try {
    // DNS rebinding: refuse any Host that is not the loopback address on our port, before routing.
    if (!isAllowedHost(req.headers.host, PORT, LAN_NAMES)) {
      return send(res, 403, "forbidden: bad host\n", "text/plain; charset=utf-8");
    }
    if (req.method !== "GET" && req.method !== "HEAD") {
      return send(res, 405, "method not allowed", "text/plain; charset=utf-8");
    }
    const url = new URL(req.url ?? "/", `http://${HOST}:${PORT}`);
    const path = url.pathname;

    if (path === "/api/sessions") {
      return sendJson(res, 200, listSessions());
    }

    const m = /^\/api\/session\/([^/]+)$/.exec(path);
    if (m) {
      let id: string;
      try {
        id = decodeURIComponent(m[1]);
      } catch {
        return send(res, 400, "bad session id: malformed percent-encoding\n", "text/plain; charset=utf-8");
      }
      try {
        return sendJson(res, 200, parseSession(id));
      } catch (err) {
        if (err instanceof SessionNotFoundError) return sendJson(res, 404, { error: "session not found" });
        throw err;
      }
    }

    if (path === "/api/live") {
      return sendJson(res, 200, live.snapshot());
    }

    if (path === "/api/live/tasks") {
      const session = url.searchParams.get("session");
      if (session === null || !isValidSessionId(session)) {
        return sendJson(res, 400, { error: "bad or missing session id" });
      }
      const tasks = live.codexTasks(session) ?? readSessionTasks(session);
      if (tasks === null) return sendJson(res, 400, { error: "bad or missing session id" });
      return sendJson(res, 200, { tasks });
    }

    if (path === "/api/live/bash") {
      const session = url.searchParams.get("session");
      if (session === null || !isValidSessionId(session)) {
        return sendJson(res, 400, { error: "bad or missing session id" });
      }
      return sendJson(res, 200, { calls: live.bashTop(session) });
    }

    if (path === "/api/live/stream") {
      return streamLive(req, res);
    }

    if (path === "/" || path === "/index.html") {
      return send(res, 200, readFileSync(join(here, "index.html"), "utf8"), "text/html; charset=utf-8");
    }

    if (path === "/live" || path === "/live.html") {
      return send(res, 200, readFileSync(join(here, "live.html"), "utf8"), "text/html; charset=utf-8");
    }

    if (path === "/main.js") {
      // Cache the bundle, but drop a failed attempt so the next request retries the build.
      mainJs ??= bundleClient(false).catch((err: unknown) => {
        mainJs = null;
        throw err;
      });
      return send(res, 200, await mainJs, "text/javascript; charset=utf-8");
    }

    if (path === "/live.js") {
      // Cache the bundle, but drop a failed attempt so the next request retries the build.
      liveJs ??= bundleLive(false).catch((err: unknown) => {
        liveJs = null;
        throw err;
      });
      return send(res, 200, await liveJs, "text/javascript; charset=utf-8");
    }

    return send(res, 404, "not found", "text/plain; charset=utf-8");
  } catch (err) {
    console.error(err);
    return send(res, 500, String(err), "text/plain; charset=utf-8");
  }
});

server.listen(PORT, BIND, () => {
  if (!LAN) {
    console.log(`session-plot listening on http://${HOST}:${PORT}`);
    return;
  }
  console.log(`session-plot listening on http://${BIND}:${PORT} (LAN mode)`);
  for (const name of LAN_NAMES) {
    console.log(`  reachable at http://${name}:${PORT}`);
  }
  console.log(
    "WARNING: LAN mode is on. Session data (prompts, transcripts, tasks) is now exposed to your local network.",
  );
});
