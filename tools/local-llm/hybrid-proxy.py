#!/usr/bin/env python3
"""Loopback Claude router: existing Ollama hybrid mode or isolated GPT mode.

The default profile preserves the historic LOCAL_DISPATCH/Ollama behavior. The
`gpt` profile sends Claude Haiku Messages API calls to official Anthropic and
GPT model calls to a fixed loopback GPT proxy. It never falls back between them.
Stdlib only; no request headers, bodies, or credentials are logged.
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
LOCAL_MODEL = os.environ.get("LOCAL_LLM_MODEL", "hf.co/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_XL")
LOCAL_NAME = LOCAL_MODEL.split(":", 1)[0]
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
OLLAMA = OLLAMA_HOST if OLLAMA_HOST.startswith("http") else "http://" + OLLAMA_HOST
DISPATCH_HEADER = "x-local-dispatch"
HAIKU_PREFIXES = ("claude-haiku", "claude-3-5-haiku", "claude-3-haiku")
HOP_BY_HOP = {"host", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "content-length"}
STRIP_BODY_FIELDS = ()
STRIP_TOOL_TYPES = ()
STRIP_HEADERS = ("x-api-key", "authorization")
TIMEOUT = 600
GPT_MODEL_PATTERN = re.compile(r"^gpt-[A-Za-z0-9][A-Za-z0-9._:/-]*(?:\[1m\])?$", re.IGNORECASE)
NATIVE_MODEL = "claude-haiku-5-5"
GPT_MODEL_HINT = re.compile(r"\[1m\]$")
GPT_ALLOWED_HEADERS = {"accept", "content-type", "anthropic-version", "anthropic-beta"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener(no_proxy=False):
    handlers = [NoRedirect()]
    if no_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


# Preserve legacy Ollama profile opener behavior. GPT profile uses these strict openers only.
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
REMOTE_OPENER = urllib.request.build_opener()
GPT_LOCAL_OPENER = _opener(no_proxy=True)
GPT_REMOTE_OPENER = _opener()


def is_hop_by_hop(name):
    low = name.lower()
    return low in HOP_BY_HOP or low.startswith("proxy-")


def is_local_model(model):
    return isinstance(model, str) and (model == LOCAL_MODEL or model.startswith(LOCAL_NAME))


def is_haiku(model):
    return isinstance(model, str) and model.startswith(HAIKU_PREFIXES)


def is_native_model(model):
    return model == NATIVE_MODEL


def is_gpt_model(model):
    return isinstance(model, str) and bool(GPT_MODEL_PATTERN.fullmatch(model))


def local_body(body):
    """Historic Ollama request transformation."""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("request body is not a JSON object")
    data["model"] = LOCAL_MODEL
    for key in STRIP_BODY_FIELDS:
        data.pop(key, None)
    tools = data.get("tools")
    if STRIP_TOOL_TYPES and isinstance(tools, list):
        data["tools"] = [t for t in tools if not (isinstance(t, dict) and t.get("type") in STRIP_TOOL_TYPES)]
    return json.dumps(data).encode()


def gpt_body(body, model, route="/v1/messages"):
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("request body is not a JSON object")
    data.pop("metadata", None)
    data["model"] = model  # preserve proxy-recognized [1m] model hints
    bare = GPT_MODEL_HINT.sub("", model).lower()
    if route == "/v1/messages" and (bare == "gpt-6.2-sol" or (bare.startswith("gpt-") and bare.endswith("-sol"))):
        config = data.get("output_config")
        if not isinstance(config, dict):
            config = {}
            data["output_config"] = config
        config["effort"] = "high"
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
            profile = getattr(self.server, "profile", "ollama")
            if profile == "gpt":
                result = {"ok": True, "profile": "gpt", "gpt_proxy_port": self.server.gpt_port,
                          "routing": "split", "fallback": False}
            else:
                result = {"ok": True, "local_model": LOCAL_MODEL, "ollama": OLLAMA_HOST,
                          "routing": "header", "fallback": True}
            self._send_bytes(200, [("Content-Type", "application/json")], json.dumps(result).encode())
            return
        try:
            body = read_body(self)
        except (ValueError, OSError):
            self._send_error(400, "hybrid-proxy: malformed request body")
            return
        model = None
        if self.command == "POST" and body:
            try:
                parsed = json.loads(body)
                model = parsed.get("model") if isinstance(parsed, dict) else None
            except (ValueError, AttributeError):
                model = None
        if getattr(self.server, "profile", "ollama") == "gpt":
            self._handle_gpt(body, model, route, started)
            return
        self._handle_ollama(body, model, started)

    def _handle_gpt(self, body, model, route, started):
        if self.command != "POST" or route not in ("/v1/messages", "/v1/messages/count_tokens"):
            self._send_error(404, "hybrid-proxy: unsupported route for gpt profile")
            self._log(model, "none", 404, started)
            return
        if not isinstance(model, str):
            self._send_error(400, "hybrid-proxy: request must name a supported model")
            self._log(None, "none", 400, started)
            return
        if is_native_model(model):
            auth = self.headers.get("Authorization", "")
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            blocked_tokens = {"placeholder", "your_api_key", "your-api-key", "none", "null", "unused",
                              "dummy", "ollama", "test", "token", "changeme", "your-token"}
            if (not token or token.lower() in blocked_tokens or token.lower().startswith(("sk-ant-api", "example", "replace-me"))):
                self._send_error(401, "hybrid-proxy: valid bearer authorization required for Anthropic")
                self._log(model, "anthropic", 401, started)
                return
            if "oauth-2025-04-20" not in (self.headers.get("anthropic-beta", "").lower()):
                self._send_error(400, "hybrid-proxy: Anthropic OAuth beta header required")
                self._log(model, "anthropic", 400, started)
                return
            if "x-api-key" in self.headers:
                self._send_error(400, "hybrid-proxy: x-api-key is not accepted for native Haiku")
                self._log(model, "anthropic", 400, started)
                return
            # For native requests retain only transport and Anthropic protocol headers.
            headers = self._forward_headers((), allow={"accept", "content-type", "anthropic-version", "anthropic-beta", "authorization"})
            self._proxy_remote(body, headers, model, "anthropic", started, base=self.server.anthropic_url,
                               opener=self.server.gpt_remote_opener, reject_redirect=True)
            return
        if is_gpt_model(model) and route in ("/v1/messages", "/v1/messages/count_tokens"):
            try:
                outgoing = gpt_body(body, model, route)
            except (ValueError, TypeError):
                self._send_error(400, "hybrid-proxy: malformed JSON request")
                self._log(model, "gpt", 400, started)
                return
            headers = self._forward_headers((), allow=GPT_ALLOWED_HEADERS)
            self._proxy_gpt(outgoing, headers, model, started)
            return
        self._send_error(400, "hybrid-proxy: unsupported model or endpoint")
        self._log(model, "none", 400, started)

    def _handle_ollama(self, body, model, started):
        dispatch_mode = (self.headers.get(DISPATCH_HEADER) or "").strip().lower()
        if dispatch_mode == "all" and self.command == "POST" and isinstance(model, str):
            kind = "all"
        elif dispatch_mode in ("1", "subagents") and is_haiku(model):
            kind = "header"
        elif is_local_model(model):
            kind = "model"
        else:
            kind = None
        original = self._forward_headers(())
        if kind is None:
            self._proxy_remote(body, original, model, "anthropic", started, base=ANTHROPIC)
            return
        local_headers = self._forward_headers(STRIP_HEADERS)
        local_headers["Authorization"] = "Bearer ollama"
        resp, err = self._open(OLLAMA, local_body(body), local_headers, LOCAL_OPENER)
        reason = f"ollama {err}" if err else ""
        if resp is not None and kind == "header" and resp.getcode() >= 400:
            code = resp.getcode()
            resp.close()
            resp, reason = None, f"ollama HTTP {code}"
        if resp is None and kind == "header":
            self._proxy_remote(body, original, model, "anthropic-fallback", started, reason, base=ANTHROPIC)
            return
        if resp is None:
            self._send_error(502, f"hybrid-proxy: {reason}")
            self._log(model, "ollama", 502, started)
            return
        self._relay_log(resp, model, "ollama", started)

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

    def _proxy_gpt(self, body, headers, model, started):
        resp, err = self._open(self.server.gpt_url, body, headers, self.server.gpt_local_opener)
        if resp is None:
            self._send_error(502, "hybrid-proxy: GPT upstream unavailable")
            self._log(model, "gpt", 502, started, fallback="none")
            return
        self._relay_log(resp, model, "gpt", started, reject_redirect=True)

    def _proxy_remote(self, body, headers, model, backend, started, fallback="", base=None,
                      opener=None, reject_redirect=False):
        resp, err = self._open(base or ANTHROPIC, body, headers, opener or REMOTE_OPENER)
        if resp is None:
            self._send_error(502, f"hybrid-proxy: {backend} upstream unavailable")
            self._log(model, backend, 502, started, fallback=fallback)
            return
        self._relay_log(resp, model, backend, started, fallback=fallback, reject_redirect=reject_redirect)

    def _relay_log(self, resp, model, backend, started, fallback="", reject_redirect=False):
        status, err = resp.getcode(), ""
        if reject_redirect and 300 <= status < 400:
            resp.close()
            self._send_error(502, "hybrid-proxy: upstream redirect refused")
            self._log(model, backend, 502, started, fallback="none")
            return
        try:
            self._relay(status, resp)
        except OSError as exc:
            err = type(exc).__name__
        finally:
            resp.close()
        self._log(model, backend, status, started, err, fallback)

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

    def _log(self, model, backend, status, started, err="", fallback=""):
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        ms = (time.monotonic() - started) * 1000
        model_text = json.dumps(model)[:80] if model is not None else "-"
        route_text = json.dumps(self.path.split("?", 1)[0])[:200]
        suffix = f" err={err}" if err else ""
        if fallback:
            if fallback == "none":
                suffix += " fallback=none"
            elif backend == "anthropic-fallback":
                suffix += f" fallback={json.dumps(fallback)[:200]}"
            else:
                suffix += " fallback=upstream"
        sys.stderr.write(f"{stamp} {self.command} {route_text} model={model_text} "
                         f"backend={backend} status={status} {ms:.0f}ms{suffix}\n")
        sys.stderr.flush()

    def log_message(self, format, *args):
        pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


def make_server(port, profile="ollama", *, gpt_port=None, gpt_url=None, anthropic_url=None,
                gpt_remote_opener=None, gpt_local_opener=None):
    """Factory allows tests to inject fake upstreams without production env URL overrides."""
    server = ThreadingServer(("127.0.0.1", port), Handler)
    server.profile = profile
    server.gpt_port = gpt_port
    server.gpt_url = gpt_url or (f"http://127.0.0.1:{gpt_port}" if gpt_port else "")
    server.anthropic_url = anthropic_url or "https://api.anthropic.com"
    server.gpt_remote_opener = gpt_remote_opener or GPT_REMOTE_OPENER
    server.gpt_local_opener = gpt_local_opener or GPT_LOCAL_OPENER
    return server


def main():
    parser = argparse.ArgumentParser(description="Claude Code hybrid proxy")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--profile", choices=("ollama", "gpt"), default=None)
    args = parser.parse_args()
    profile = args.profile or os.environ.get("HYBRID_PROFILE", "ollama")
    if profile not in ("ollama", "gpt"):
        print("HYBRID_PROFILE must be ollama or gpt", file=sys.stderr)
        return 2
    if profile == "gpt":
        raw_router = args.port if args.port is not None else os.environ.get("GPT_ROUTER_PORT", "18766")
        raw_gpt = os.environ.get("GPT_PROXY_PORT", "18765")
        try:
            port, gpt_port = _valid_port(raw_router), _valid_port(raw_gpt)
            if port == gpt_port:
                raise ValueError("router and GPT proxy ports must differ")
        except ValueError as exc:
            print(f"GPT profile invalid ports: {exc}", file=sys.stderr)
            return 2
        try:
            server = make_server(port, "gpt", gpt_port=gpt_port)
        except OSError as exc:
            print(f"hybrid-proxy cannot bind 127.0.0.1:{port}: {exc}", file=sys.stderr)
            return 1
        print(f"hybrid-proxy gpt profile on 127.0.0.1:{port}, GPT proxy 127.0.0.1:{gpt_port}, Anthropic official HTTPS, pid {os.getpid()}",
              file=sys.stderr, flush=True)
    else:
        raw_port = args.port if args.port is not None else os.environ.get("HYBRID_PORT", "4000")
        try:
            port = _valid_port(raw_port)
        except ValueError:
            print(f"HYBRID_PORT must be a port number, got: {raw_port}", file=sys.stderr)
            return 2
        try:
            server = make_server(port, "ollama")
        except OSError as exc:
            print(f"hybrid-proxy cannot bind 127.0.0.1:{port}: {exc}", file=sys.stderr)
            return 1
        print(f"hybrid-proxy on 127.0.0.1:{port}: {LOCAL_MODEL} via {OLLAMA}, other requests to {ANTHROPIC}, pid {os.getpid()}",
              file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
