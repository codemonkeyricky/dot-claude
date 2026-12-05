"""Tests for hybrid-proxy.py: family routing by model name, credentials, streaming, logging.

Run: python3 -I tools/local-llm/test_hybrid_proxy.py (from the repo root), or python3 -I test_hybrid_proxy.py inside tools/local-llm
Starts the real proxy as a subprocess against fake Ollama, fake GPT and fake Anthropic HTTP servers (threads)
that record what they receive. Stdlib only.
"""
import http.client
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = os.path.join(HERE, "hybrid-proxy.py")
OLLAMA_MODEL = "qwen3.8:27b"
OLLAMA_HF_MODEL = "hf.co/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_XL[1m]"
OLLAMA_HF_NAME = "hf.co/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_XL"
GPT_MODEL = "gpt-6-luna[1m]"
JOB_TMP = os.path.join(os.environ.get("CLAUDE_JOB_DIR", tempfile.gettempdir()), "tmp")
os.makedirs(JOB_TMP, exist_ok=True)
HAIKU = "claude-haiku-5-5"
OPUS = "claude-opus-5-5"
AUTH = "sk-ant-oat01-TEST-OAUTH-TOKEN"
API_KEY = "sk-ant-api-TEST-KEY"
MARKER = "SECRET-MARKER-4242"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def claude_body(model, marker=MARKER):
    return json.dumps({
        "model": model,
        "max_tokens": 32,
        "system": [{"type": "text", "text": f"system {marker}", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": f"hello {marker}"}],
        "metadata": {"user_id": "u1"},
        "tools": [{"name": "Bash", "input_schema": {"type": "object"}},
                  {"type": "web_search_20250305", "name": "web_search"}],
        "stream": False,
    }).encode()


class Backend:
    """A fake upstream: records requests, answers with `status` and `reply` (bytes) or streams `events`."""

    def __init__(self, name):
        self.name = name
        self.requests = []
        self.status = 200
        self.reply = json.dumps({"id": f"msg-{name}", "type": "message"}).encode()
        self.events = None  # list of byte chunks streamed with a gap; set for the streaming test
        self.release = threading.Event()
        self.gap_ok = None
        self.redirect_to = None
        backend = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                backend.requests.append({
                    "method": self.command, "path": self.path, "body": body,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })
                if backend.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", backend.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if backend.events is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for i, chunk in enumerate(backend.events):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        if i == 0:  # hold the rest until the client has read the first event
                            backend.gap_ok = backend.release.wait(5)
                    return
                self.send_response(backend.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(backend.reply)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(backend.reply)

            do_GET = do_POST = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Proxy:
    def __init__(self, ollama_port, anthropic_port, gpt_port, extra_env=None):
        self.port = free_port()
        self.log = tempfile.NamedTemporaryFile("w+", suffix=".log", dir=JOB_TMP, delete=False)
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env.update({
            "HYBRID_PORT": str(self.port),
            "OLLAMA_HOST": f"127.0.0.1:{ollama_port}",
            "HYBRID_ANTHROPIC_URL": f"http://127.0.0.1:{anthropic_port}",
            "HYBRID_GPT_URL": f"http://127.0.0.1:{gpt_port}",
            "NO_PROXY": "127.0.0.1,localhost",
        })
        env.update(extra_env or {})
        self.proc = subprocess.Popen([sys.executable, "-I", PROXY], env=env,
                                     stdout=subprocess.DEVNULL, stderr=self.log)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                self.request("GET", "/_hybrid/health")
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("proxy did not start")

    def request(self, method, path, body=None, headers=None):
        """(status, body bytes, response) via a raw HTTP/1.0 connection to the proxy."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, data, resp)
        conn.close()
        return out

    def log_text(self):
        self.log.flush()
        with open(self.log.name) as fh:
            return fh.read()

    def wait_log(self, needle, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            text = self.log_text()
            if needle in text:
                return text
            time.sleep(0.05)
        return self.log_text()

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()
        os.unlink(self.log.name)


def post(proxy, body, model_headers):
    headers = {"content-type": "application/json", "anthropic-version": "2023-06-01",
               "anthropic-beta": "prompt-caching-2024-07-31"}
    headers.update(model_headers)
    return proxy.request("POST", "/v1/messages", body=body, headers=headers)


class RouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ollama = Backend("ollama")
        cls.anthropic = Backend("anthropic")
        cls.gpt = Backend("gpt")
        cls.proxy = Proxy(cls.ollama.port, cls.anthropic.port, cls.gpt.port)

    @classmethod
    def tearDownClass(cls):
        cls.proxy.stop()
        cls.ollama.close()
        cls.anthropic.close()
        cls.gpt.close()

    def setUp(self):
        for backend in (self.ollama, self.anthropic, self.gpt):
            backend.requests.clear()
            backend.status = 200
            backend.events = None
            backend.redirect_to = None
        self.ollama.reply = json.dumps({"id": "msg-ollama", "type": "message", "content": [{"text": "OK"}]}).encode()

    def auth_headers(self):
        return {"authorization": f"Bearer {AUTH}", "x-api-key": API_KEY}

    def test_gpt_model_goes_to_gpt_with_metadata_stripped_and_no_credentials(self):
        body = claude_body(GPT_MODEL)
        status, data, _ = post(self.proxy, body, {**self.auth_headers(), "x-local-dispatch": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["id"], "msg-gpt")
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.anthropic.requests, [])
        self.assertEqual(len(self.gpt.requests), 1)
        req = self.gpt.requests[0]
        sent = json.loads(req["body"])
        self.assertEqual(sent["model"], GPT_MODEL)  # [1m] hint kept for the GPT proxy
        self.assertNotIn("metadata", sent)
        self.assertEqual(sent["messages"], json.loads(body)["messages"])
        self.assertEqual(sent["tools"], json.loads(body)["tools"])
        self.assertNotIn("authorization", req["headers"])
        self.assertNotIn("x-api-key", req["headers"])
        for value in req["headers"].values():
            self.assertNotIn(AUTH, value)
            self.assertNotIn(API_KEY, value)
        self.assertIn("backend=gpt status=200", self.proxy.wait_log("backend=gpt status=200"))

    def test_gpt_upstream_headers_are_allowlisted(self):
        headers = {**self.auth_headers(), "cookie": "session=private", "x-extra-secret": "private",
                   "accept": "application/json", "accept-encoding": "gzip",
                   "x-claude-code-session-id": "sess-1234", "x-claude-code-agent-id": "agent-private"}
        status, _, _ = post(self.proxy, claude_body(GPT_MODEL), headers)
        self.assertEqual(status, 200)
        sent = self.gpt.requests[-1]["headers"]
        allowed = {"accept", "content-type", "anthropic-version", "anthropic-beta", "x-claude-code-session-id",
                   "host", "content-length", "connection", "user-agent", "accept-encoding"}  # last five added by urllib
        self.assertLessEqual(set(sent), allowed)
        self.assertNotEqual(sent.get("accept-encoding"), "gzip")  # the caller's value is not forwarded
        self.assertEqual(sent["anthropic-version"], "2023-06-01")
        self.assertEqual(sent["x-claude-code-session-id"], "sess-1234")
        self.assertNotIn("x-claude-code-agent-id", sent)
        self.assertNotIn("authorization", sent)
        self.assertNotIn("x-api-key", sent)
        self.assertNotIn("cookie", sent)
        self.assertNotIn("x-extra-secret", sent)

    def test_gpt_sol_models_get_high_effort_on_messages_only(self):
        body = json.dumps({"model": "gpt-6.2-sol[1m]", "max_tokens": 8, "messages": [],
                           "metadata": {"user_id": "private"}, "output_config": {"effort": "medium"}}).encode()
        status, _, _ = post(self.proxy, body, self.auth_headers())
        self.assertEqual(status, 200)
        sent = json.loads(self.gpt.requests[-1]["body"])
        self.assertEqual(sent["output_config"]["effort"], "high")
        self.assertEqual(sent["model"], "gpt-6.2-sol[1m]")
        self.assertNotIn("metadata", sent)
        count_body = json.dumps({"model": "gpt-6.2-sol", "messages": [], "output_config": {"effort": "low"}}).encode()
        status, _, _ = self.proxy.request("POST", "/v1/messages/count_tokens", body=count_body,
                                          headers={"content-type": "application/json", **self.auth_headers()})
        self.assertEqual(status, 200)
        self.assertEqual(self.gpt.requests[-1]["path"], "/v1/messages/count_tokens")
        self.assertEqual(json.loads(self.gpt.requests[-1]["body"])["output_config"]["effort"], "low")

    def test_gpt_plain_model_gains_no_effort(self):
        body = json.dumps({"model": "gpt-6.1", "max_tokens": 8, "messages": []}).encode()
        status, _, _ = post(self.proxy, body, self.auth_headers())
        self.assertEqual(status, 200)
        self.assertNotIn("output_config", json.loads(self.gpt.requests[-1]["body"]))

    def test_gpt_refuses_other_routes_and_bad_model_names_locally(self):
        body = json.dumps({"model": "gpt-6.1", "messages": []}).encode()
        status, _, _ = self.proxy.request("POST", "/v1/models", body=body,
                                          headers={"content-type": "application/json", **self.auth_headers()})
        self.assertEqual(status, 404)
        status, _, _ = self.proxy.request("POST", "/v1/chat/completions", body=body,
                                          headers={"content-type": "application/json", **self.auth_headers()})
        self.assertEqual(status, 404)
        for model in ("gpt-6 luna", "gpt-6_luna!"):
            status, _, _ = post(self.proxy, json.dumps({"model": model, "messages": []}).encode(), self.auth_headers())
            self.assertEqual(status, 400)
        self.assertEqual(self.gpt.requests, [])
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.anthropic.requests, [])

    def test_gpt_oss_and_colon_or_slash_models_go_to_ollama(self):
        for model in ("gpt-oss:20b", "gpt-oss-120b", "gpt-6:latest", "gpt-6/luna"):
            status, _, _ = post(self.proxy, json.dumps({"model": model, "messages": []}).encode(), self.auth_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(self.ollama.requests[-1]["body"])["model"], model)
            self.assertEqual(self.ollama.requests[-1]["headers"]["authorization"], "Bearer ollama")
        self.assertEqual(self.gpt.requests, [])
        self.assertEqual(self.anthropic.requests, [])

    def test_gpt_opener_ignores_proxy_env_vars(self):
        dead_proxy = f"http://127.0.0.1:{free_port()}"
        proxy = Proxy(self.ollama.port, self.anthropic.port, self.gpt.port,
                      extra_env={"HTTP_PROXY": dead_proxy, "http_proxy": dead_proxy, "NO_PROXY": "", "no_proxy": ""})
        try:
            status, data, _ = post(proxy, claude_body(GPT_MODEL), self.auth_headers())
            self.assertEqual(status, 200, data)
            self.assertEqual(len(self.gpt.requests), 1)
        finally:
            proxy.stop()

    def test_anthropic_redirect_is_refused_without_following(self):
        sink = Backend("redirect-target")
        try:
            self.anthropic.redirect_to = f"http://127.0.0.1:{sink.port}/stolen"
            status, data, _ = post(self.proxy, claude_body(OPUS), self.auth_headers())
            self.assertEqual(status, 502)
            self.assertIn(b"redirect refused", data)
            self.assertEqual(sink.requests, [])
        finally:
            sink.close()

    def test_ollama_model_keeps_name_minus_1m_and_replaces_credentials(self):
        body = claude_body(OLLAMA_HF_MODEL)
        status, data, _ = post(self.proxy, body, {**self.auth_headers(), "x-local-dispatch": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["id"], "msg-ollama")
        self.assertEqual(self.anthropic.requests, [])
        self.assertEqual(self.gpt.requests, [])
        self.assertEqual(len(self.ollama.requests), 1)
        req = self.ollama.requests[0]
        sent = json.loads(req["body"])
        self.assertEqual(sent["model"], OLLAMA_HF_NAME)
        self.assertEqual(sent["metadata"], {"user_id": "u1"})  # nothing in STRIP_* today: fields kept
        self.assertEqual(sent["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(req["headers"]["authorization"], "Bearer ollama")
        self.assertNotIn("x-api-key", req["headers"])
        self.assertNotIn("x-local-dispatch", req["headers"])
        self.assertIn("backend=ollama status=200", self.proxy.wait_log("backend=ollama status=200"))

    def test_claude_model_goes_to_anthropic_with_auth_intact(self):
        body = claude_body(OPUS)
        status, data, _ = post(self.proxy, body, self.auth_headers())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["id"], "msg-anthropic")
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.gpt.requests, [])
        self.assertEqual(len(self.anthropic.requests), 1)
        req = self.anthropic.requests[0]
        self.assertEqual(req["body"], body)
        self.assertEqual(req["headers"]["authorization"], f"Bearer {AUTH}")
        self.assertEqual(req["headers"]["x-api-key"], API_KEY)
        self.assertIn("backend=anthropic status=200", self.proxy.wait_log("backend=anthropic status=200"))

    def test_haiku_model_goes_to_anthropic_byte_identical(self):
        body = claude_body(HAIKU)
        status, _, _ = post(self.proxy, body, self.auth_headers())
        self.assertEqual(status, 200)
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.anthropic.requests[0]["body"], body)

    def test_get_goes_to_anthropic_unchanged(self):
        status, _, _ = self.proxy.request("GET", "/v1/models?limit=5", headers=self.auth_headers())
        self.assertEqual(status, 200)
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.gpt.requests, [])
        req = self.anthropic.requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["path"], "/v1/models?limit=5")
        self.assertEqual(req["headers"]["authorization"], f"Bearer {AUTH}")

    def test_request_without_string_model_goes_to_anthropic_unchanged(self):
        bodies = [json.dumps({"max_tokens": 8, "messages": []}).encode(), json.dumps({"model": None}).encode()]
        for body in bodies:
            status, _, _ = post(self.proxy, body, self.auth_headers())
            self.assertEqual(status, 200)
        self.assertEqual([r["body"] for r in self.anthropic.requests], bodies)
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.gpt.requests, [])

    def test_other_model_names_route_to_ollama_with_name_kept(self):
        body = json.dumps({"model": OLLAMA_MODEL, "max_tokens": 8, "messages": []}).encode()
        post(self.proxy, body, self.auth_headers())
        self.assertEqual(len(self.ollama.requests), 1)
        req = self.ollama.requests[0]
        self.assertEqual(json.loads(req["body"])["model"], OLLAMA_MODEL)
        self.assertEqual(req["headers"]["authorization"], "Bearer ollama")
        self.assertEqual(self.anthropic.requests, [])
        self.assertEqual(self.gpt.requests, [])

    def test_x_local_dispatch_is_never_forwarded(self):
        for model in (OLLAMA_MODEL, GPT_MODEL, OPUS):
            for name in ("x-local-dispatch", "X-Local-Dispatch"):
                status, _, _ = post(self.proxy, claude_body(model), {name: "all", **self.auth_headers()})
                self.assertEqual(status, 200)
        seen = self.ollama.requests + self.gpt.requests + self.anthropic.requests
        self.assertEqual(len(seen), 6)
        for req in seen:
            self.assertNotIn("x-local-dispatch", req["headers"])

    def test_unreachable_backend_is_502_naming_it_and_nothing_goes_to_anthropic(self):
        proxy = Proxy(free_port(), self.anthropic.port, self.gpt.port)  # nothing listens on the Ollama port
        try:
            status, data, _ = post(proxy, claude_body(OLLAMA_MODEL), self.auth_headers())
            self.assertEqual(status, 502)
            self.assertIn(b"hybrid-proxy: ollama unreachable:", data)
            self.assertEqual(self.anthropic.requests, [])
            self.assertEqual(self.gpt.requests, [])
            text = proxy.wait_log("backend=ollama status=502")
            self.assertIn("backend=ollama status=502", text)
            self.assertNotIn("fallback", text)
        finally:
            proxy.stop()
        proxy = Proxy(self.ollama.port, self.anthropic.port, free_port())  # nothing listens on the GPT port
        try:
            status, data, _ = post(proxy, claude_body(GPT_MODEL), self.auth_headers())
            self.assertEqual(status, 502)
            self.assertIn(b"hybrid-proxy: gpt unreachable:", data)
            self.assertEqual(self.anthropic.requests, [])
            self.assertEqual(self.ollama.requests, [])
            self.assertIn("backend=gpt status=502", proxy.wait_log("backend=gpt status=502"))
        finally:
            proxy.stop()

    def test_backend_error_status_is_relayed_not_retried(self):
        self.ollama.status = 500
        status, _, _ = post(self.proxy, claude_body(OLLAMA_MODEL), self.auth_headers())
        self.assertEqual(status, 500)
        self.assertEqual(len(self.ollama.requests), 1)
        self.assertEqual(self.anthropic.requests, [])
        self.gpt.status = 429
        status, data, _ = post(self.proxy, claude_body(GPT_MODEL), self.auth_headers())
        self.assertEqual(status, 429)
        self.assertEqual(len(self.gpt.requests), 1)
        self.assertEqual(self.anthropic.requests, [])

    def test_gpt_redirect_is_refused_without_following(self):
        sink = Backend("redirect-target")
        try:
            self.gpt.redirect_to = f"http://127.0.0.1:{sink.port}/stolen"
            status, data, _ = post(self.proxy, claude_body(GPT_MODEL), self.auth_headers())
            self.assertEqual(status, 502)
            self.assertIn(b"redirect refused", data)
            self.assertEqual(sink.requests, [])
            self.assertEqual(self.anthropic.requests, [])
        finally:
            sink.close()

    def test_path_and_query_are_forwarded_unchanged(self):
        body = json.dumps({"model": HAIKU, "messages": []}).encode()
        status, _, _ = self.proxy.request("POST", "/v1/messages/count_tokens?trace=1", body=body,
                                          headers={"content-type": "application/json", **self.auth_headers()})
        self.assertEqual(status, 200)
        self.assertEqual(self.anthropic.requests[-1]["path"], "/v1/messages/count_tokens?trace=1")
        self.assertEqual(self.anthropic.requests[-1]["body"], body)
        body = json.dumps({"model": GPT_MODEL, "messages": []}).encode()
        status, _, _ = self.proxy.request("POST", "/v1/messages/count_tokens?trace=2", body=body,
                                          headers={"content-type": "application/json", **self.auth_headers()})
        self.assertEqual(status, 200)
        self.assertEqual(self.gpt.requests[-1]["path"], "/v1/messages/count_tokens?trace=2")
        self.assertEqual(self.gpt.requests[-1]["body"], body)

    def test_path_not_starting_with_slash_is_refused_400(self):
        sock = socket.create_connection(("127.0.0.1", self.proxy.port), timeout=10)
        data = b""
        try:
            sock.sendall(b"POST v1/messages HTTP/1.0\r\nContent-Length: 0\r\n\r\n")
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        finally:
            sock.close()
        self.assertTrue(data.startswith(b"HTTP/1.0 400"), data[:120])
        self.assertIn(b"request path must start with /", data)
        self.assertEqual(self.ollama.requests, [])
        self.assertEqual(self.anthropic.requests, [])
        self.assertEqual(self.gpt.requests, [])

    def test_streaming_is_relayed_as_it_arrives(self):
        self.ollama.events = [b"event: message_start\ndata: {}\n\n", b"event: message_stop\ndata: {}\n\n"]
        self.ollama.release = threading.Event()
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.port, timeout=10)
        headers = {"content-type": "application/json", **self.auth_headers()}
        conn.request("POST", "/v1/messages", body=claude_body(OLLAMA_MODEL), headers=headers)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        first = resp.readline()
        self.assertEqual(first, b"event: message_start\n")  # arrived before the fake sent the second event
        self.ollama.release.set()
        rest = resp.read()
        conn.close()
        self.assertTrue(self.ollama.gap_ok, "first SSE event was not relayed before the upstream sent the rest")
        self.assertIn(b"event: message_stop", rest)
        self.assertEqual(self.anthropic.requests, [])
        self.assertEqual(self.gpt.requests, [])

    def test_health_reports_family_routing(self):
        status, data, _ = self.proxy.request("GET", "/_hybrid/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {
            "ok": True,
            "routing": "family",
            "ollama": f"127.0.0.1:{self.ollama.port}",
            "gpt": f"http://127.0.0.1:{self.gpt.port}",
        })

    def test_log_never_contains_headers_or_bodies(self):
        self.gpt.status = 500
        post(self.proxy, claude_body(GPT_MODEL), {**self.auth_headers(), "x-local-dispatch": "1"})
        post(self.proxy, claude_body(OLLAMA_HF_MODEL), self.auth_headers())
        self.proxy.wait_log("backend=gpt status=500")
        text = self.proxy.wait_log("backend=ollama status=200")
        self.assertIn("backend=gpt status=500", text)
        for secret in (AUTH, API_KEY, MARKER, "x-api-key", "authorization", "x-local-dispatch", "Bearer"):
            self.assertNotIn(secret, text)

    def test_local_body_strips_configured_fields_only(self):
        spec = importlib.util.spec_from_file_location("hybrid_proxy_mod", PROXY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        raw = claude_body(OLLAMA_HF_MODEL)
        self.assertEqual(json.loads(mod.local_body(raw, OLLAMA_MODEL))["model"], OLLAMA_MODEL)
        saved_fields, saved_types = mod.STRIP_BODY_FIELDS, mod.STRIP_TOOL_TYPES
        try:
            mod.STRIP_BODY_FIELDS = ("metadata",)
            mod.STRIP_TOOL_TYPES = ("web_search_20250305",)
            out = json.loads(mod.local_body(raw, OLLAMA_MODEL))
            self.assertNotIn("metadata", out)
            self.assertEqual([t["name"] for t in out["tools"]], ["Bash"])
            self.assertEqual(out["system"][0]["cache_control"], {"type": "ephemeral"})
        finally:
            mod.STRIP_BODY_FIELDS, mod.STRIP_TOOL_TYPES = saved_fields, saved_types


if __name__ == "__main__":
    unittest.main(verbosity=2)
