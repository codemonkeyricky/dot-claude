#!/usr/bin/env python3
"""Loopback Claude router that picks the backend from the request body's model name.

Family routing, no fallbacks:
- GPT family (starts with "gpt-", no ":" or "/", not "gpt-oss*"): HYBRID_GPT_URL (default
  http://127.0.0.1:18765) on POST /v1/messages and /v1/messages/count_tokens only. "metadata" is
  dropped, the model string keeps any [1m] suffix, "-sol" models get output_config.effort "high" on
  /v1/messages, only accept/content-type/anthropic-version/anthropic-beta and
  x-claude-code-session-id (for GPT prompt caching) are sent, and no Authorization header is sent. Other routes or malformed GPT model names are refused locally.
- model starts with "claude-", or the request has no string model (e.g. GET): HYBRID_ANTHROPIC_URL
  (default https://api.anthropic.com), headers and body unchanged so OAuth passes through.
- any other string model (including gpt-oss:20b): Ollama (OLLAMA_HOST), model name kept with a
  trailing [1m] removed, caller credentials dropped and Authorization set to "Bearer ollama".
An unreachable backend gives a 502 naming that backend; upstream redirects are refused with a 502;
backend HTTP error statuses are relayed. Stdlib only; no request headers, bodies, or credentials
are logged.
"""
import argparse
import datetime
import http.server
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ANTHROPIC = os.environ.get("HYBRID_ANTHROPIC_URL", "https://api.anthropic.com").rstrip("/")
GPT = os.environ.get("HYBRID_GPT_URL", "http://127.0.0.1:18765").rstrip("/")
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
OLLAMA = OLLAMA_HOST if OLLAMA_HOST.startswith("http") else "http://" + OLLAMA_HOST
DISPATCH_HEADER = "x-local-dispatch"  # never forwarded to any backend
HOP_BY_HOP = {"host", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "content-length"}
STRIP_BODY_FIELDS = ()
STRIP_TOOL_TYPES = ()
STRIP_HEADERS = ("x-api-key", "authorization")
GPT_ALLOWED_HEADERS = {"accept", "content-type", "anthropic-version", "anthropic-beta", "x-claude-code-session-id"}
TIMEOUT = 600
MODEL_HINT = re.compile(r"\[1m\]$")
GPT_MODEL_PATTERN = re.compile(r"^gpt-[A-Za-z0-9][A-Za-z0-9._:/-]*(?:\[1m\])?$", re.IGNORECASE)
GPT_ROUTES = ("/v1/messages", "/v1/messages/count_tokens")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Loopback backends ignore proxy env vars. Upstream redirects are never followed.
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
GPT_OPENER = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
REMOTE_OPENER = urllib.request.build_opener(NoRedirect())


def is_hop_by_hop(name):
    low = name.lower()
    return low in HOP_BY_HOP or low.startswith("proxy-")


def is_gpt_family(model):
    return (isinstance(model, str) and model.startswith("gpt-") and ":" not in model and "/" not in model
            and not model.startswith("gpt-oss"))


def backend_for(model):
    if not isinstance(model, str):
        return "anthropic"
    if model.startswith("claude-"):
        return "anthropic"
    if is_gpt_family(model):
        return "gpt"
    return "ollama"


def gpt_body(body, model, route):
    """GPT request transformation: drop metadata, keep the model string, raise effort for -sol models."""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("request body is not a JSON object")
    data.pop("metadata", None)
    bare = MODEL_HINT.sub("", model).lower()
    if route == "/v1/messages" and bare.startswith("gpt-") and bare.endswith("-sol"):
        config = data.get("output_config")
        if not isinstance(config, dict):
            config = {}
            data["output_config"] = config
        config["effort"] = "high"
    return json.dumps(data).encode()


def local_body(body, model):
    """Ollama request transformation: model name replaced by the requested one, configured fields stripped."""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("request body is not a JSON object")
    data["model"] = model
    for key in STRIP_BODY_FIELDS:
        data.pop(key, None)
    tools = data.get("tools")
    if STRIP_TOOL_TYPES and isinstance(tools, list):
        data["tools"] = [t for t in tools if not (isinstance(t, dict) and t.get("type") in STRIP_TOOL_TYPES)]
    return json.dumps(data).encode()


def read_body(handler):
    if "chunked" in handler.headers.get("Transfer-Encoding", "").lower():
        out = bytearray()
        while True:
            size = int(handler.rfile.readline().split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return bytes(out)
            out += handler.rfile.read(size)
            handler.rfile.readline()
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length > 0 else b""


def _valid_port(value):
    try:
        port = int(value)
        if not 1 <= port <= 65535 or str(port) != str(value):
            raise ValueError
        return port
    except (TypeError, ValueError):
        raise ValueError("port must be an integer from 1 to 65535")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "hybrid-proxy"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def _handle(self):
        started = time.monotonic()
        if not self.path.startswith("/"):
            self._send_error(400, "hybrid-proxy: request path must start with /")
            self._log(None, "none", 400, started)
            return
        route = self.path.split("?", 1)[0]
        if self.command == "GET" and route == "/_hybrid/health":
            result = {"ok": True, "routing": "family", "ollama": OLLAMA_HOST, "gpt": GPT}
            self._send_bytes(200, [("Content-Type", "application/json")], json.dumps(result).encode())
            return
        try:
            body = read_body(self)
        except (ValueError, OSError):
            self._send_error(400, "hybrid-proxy: malformed request body")
            self._log(None, "none", 400, started)
            return
        model = None
        if self.command == "POST" and body:
            try:
                parsed = json.loads(body)
                model = parsed.get("model") if isinstance(parsed, dict) else None
            except ValueError:
                model = None
        backend = backend_for(model)
        if backend == "gpt":
            self._handle_gpt(body, model, route, started)
        elif backend == "ollama":
            self._handle_ollama(body, model, started)
        else:
            self._proxy(body, self._forward_headers(()), model, "anthropic", started, ANTHROPIC, REMOTE_OPENER,
                        reject_redirect=True)

    def _handle_gpt(self, body, model, route, started):
        if self.command != "POST" or route not in GPT_ROUTES:
            self._send_error(404, "hybrid-proxy: GPT models are only served on POST /v1/messages and /v1/messages/count_tokens")
            self._log(model, "none", 404, started)
            return
        if not GPT_MODEL_PATTERN.fullmatch(model):
            self._send_error(400, "hybrid-proxy: unsupported GPT model name")
            self._log(model, "none", 400, started)
            return
        try:
            outgoing = gpt_body(body, model, route)
        except ValueError:
            self._send_error(400, "hybrid-proxy: malformed JSON request")
            self._log(model, "none", 400, started)
            return
        headers = self._forward_headers((), allow=GPT_ALLOWED_HEADERS)
        self._proxy(outgoing, headers, model, "gpt", started, GPT, GPT_OPENER, reject_redirect=True)

    def _handle_ollama(self, body, model, started):
        try:
            outgoing = local_body(body, MODEL_HINT.sub("", model))
        except ValueError:
            self._send_error(400, "hybrid-proxy: malformed JSON request")
            self._log(model, "ollama", 400, started)
            return
        headers = self._forward_headers(STRIP_HEADERS)
        headers["Authorization"] = "Bearer ollama"
        self._proxy(outgoing, headers, model, "ollama", started, OLLAMA, LOCAL_OPENER)

    def _forward_headers(self, drop, allow=None):
        headers = {}
        for key, value in self.headers.items():
            low = key.lower()
            if is_hop_by_hop(low) or low in ("accept-encoding", DISPATCH_HEADER) or low in drop:
                continue
            if allow is not None and low not in allow:
                continue
            headers[key] = value
        return headers

    def _open(self, base, data, headers, opener):
        req = urllib.request.Request(base + self.path, data=data or None, headers=headers, method=self.command)
        try:
            return opener.open(req, timeout=TIMEOUT), ""
        except urllib.error.HTTPError as exc:
            return exc, ""
        except (OSError, ValueError) as exc:
            return None, f"unreachable: {getattr(exc, 'reason', exc)}"

    def _proxy(self, body, headers, model, backend, started, base, opener, reject_redirect=False):
        resp, err = self._open(base, body, headers, opener)
        if resp is None:
            self._send_error(502, f"hybrid-proxy: {backend} {err}")
            self._log(model, backend, 502, started, err)
            return
        self._relay_log(resp, model, backend, started, reject_redirect=reject_redirect)

    def _relay_log(self, resp, model, backend, started, reject_redirect=False):
        status, err = resp.getcode(), ""
        if reject_redirect and 300 <= status < 400:
            resp.close()
            self._send_error(502, "hybrid-proxy: upstream redirect refused")
            self._log(model, backend, 502, started)
            return
        try:
            self._relay(status, resp)
        except OSError as exc:
            err = type(exc).__name__
        finally:
            resp.close()
        self._log(model, backend, status, started, err)

    def _relay(self, status, resp):
        self.send_response(status)
        for key, value in resp.headers.items():
            if not is_hop_by_hop(key) and key.lower() not in ("date", "server"):
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        src = resp.fp if isinstance(resp, urllib.error.HTTPError) and resp.fp is not None else resp
        read = src.read1 if hasattr(src, "read1") else src.read
        while True:
            chunk = read(65536)
            if not chunk:
                break
            self.wfile.write(chunk)
            self.wfile.flush()
        self.close_connection = True

    def _send_bytes(self, status, headers, body):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _send_error(self, status, message):
        body = json.dumps({"type": "error", "error": {"type": "api_error", "message": message}}).encode()
        self._send_bytes(status, [("Content-Type", "application/json")], body)

    def _log(self, model, backend, status, started, err=""):
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        ms = (time.monotonic() - started) * 1000
        model_text = json.dumps(model)[:80] if model is not None else "-"
        route_text = json.dumps(self.path.split("?", 1)[0])[:200]
        suffix = f" err={err}" if err else ""
        sys.stderr.write(f"{stamp} {self.command} {route_text} model={model_text} "
                         f"backend={backend} status={status} {ms:.0f}ms{suffix}\n")
        sys.stderr.flush()

    def log_message(self, format, *args):
        pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description="Claude Code router with family routing by model name")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    raw_port = args.port if args.port is not None else os.environ.get("HYBRID_PORT", "4000")
    try:
        port = _valid_port(raw_port)
    except ValueError:
        print(f"HYBRID_PORT must be a port number, got: {raw_port}", file=sys.stderr)
        return 2
    try:
        server = ThreadingServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"hybrid-proxy cannot bind 127.0.0.1:{port}: {exc}", file=sys.stderr)
        return 1
    print(f"hybrid-proxy on 127.0.0.1:{port}: gpt-* to {GPT}, claude-* and requests without a model to {ANTHROPIC}, "
          f"other models to {OLLAMA}, pid {os.getpid()}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
