"""Shared test helpers: local HTTP APIs, check builders and result factories."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from journeywatch.check import normalize_check

TEST_PASSWORD = "correct-horse-battery"
TEST_EMAIL = "user@example.test"


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class TestAPI:
    """Local stateful HTTP API for engine tests."""

    def __init__(self):
        self.state = {"tokens": {}, "orders": {}, "seq": 0, "requests": 0, "last_echo": None}
        self.lock = threading.Lock()
        self.server = QuietServer(("127.0.0.1", 0), _api_handler(self))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _api_handler(api: TestAPI):
    class Handler(BaseHTTPRequestHandler):
        server_version = "JourneywatchTestAPI/1.0"
        sys_version = ""

        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, body: bytes = b"", content_type: str = "application/json; charset=utf-8", extra: dict | None = None):
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def _json(self, code: int, payload, extra: dict | None = None):
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self._send(code, body, extra=extra)

        def _read_body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return b""
            if length <= 0 or length > 2_000_000:
                return b""
            return self.rfile.read(length)

        def _parts(self):
            parsed = urlsplit(self.path)
            return parsed.path, parsed.query

        def _auth(self):
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return None
            token = header[7:].strip()
            with api.lock:
                return api.state["tokens"].get(token)

        def do_GET(self):  # noqa: N802
            path, query = self._parts()
            if path == "/health":
                self._json(200, {"status": "ok", "service": "test-api", "version": "9.9"}, {"X-Request-Id": "req-health", "X-Session": "sess-123"})
                return
            if path == "/redirect":
                self._send(302, b"", extra={"Location": "/health"})
                return
            if path == "/loop":
                self._send(302, b"", extra={"Location": "/loop"})
                return
            if path.startswith("/status/"):
                try:
                    code = int(path.split("/")[-1])
                except ValueError:
                    code = 500
                if code == 204:
                    self._send(204, b"")
                else:
                    self._json(code, {"code": code})
                return
            if path == "/text":
                self._send(200, b"hello journeywatch token=abc123", "text/plain; charset=utf-8")
                return
            if path == "/bad-json":
                self._send(200, b"this is not json", "text/plain; charset=utf-8")
                return
            if path == "/inject":
                self._json(200, {"value": "${JOURNEY_SECRET}"})
                return
            if path == "/slow":
                params = parse_qs(query)
                try:
                    ms = max(0, min(int(params.get("ms", ["250"])[0]), 2000))
                except ValueError:
                    ms = 250
                time.sleep(ms / 1000.0)
                self._json(200, {"slept_ms": ms})
                return
            if path == "/big":
                body = ("x" * 1_100_000).encode("ascii")
                self._send(200, body, "text/plain; charset=utf-8")
                return
            if path == "/echo":
                self._echo()
                return
            if path.startswith("/orders/"):
                if self._auth() is None:
                    self._json(401, {"error": "unauthorized"})
                    return
                order_id = path.split("/", 2)[2]
                with api.lock:
                    order = api.state["orders"].get(order_id)
                    order = dict(order) if order else None
                if order is None:
                    self._json(404, {"error": "not found"})
                    return
                self._json(200, {"order": order})
                return
            self._json(404, {"error": "not found"})

        def _echo(self):
            raw = self._read_body()
            text = raw.decode("utf-8", errors="replace")
            parsed_json = None
            if "application/json" in (self.headers.get("Content-Type") or ""):
                try:
                    parsed_json = json.loads(text) if text else None
                except json.JSONDecodeError:
                    parsed_json = None
            path, query = self._parts()
            payload = {
                "method": self.command,
                "path": path,
                "query": {k: v[-1] for k, v in parse_qs(query, keep_blank_values=True).items()},
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": text,
                "json": parsed_json,
            }
            with api.lock:
                api.state["last_echo"] = payload
            self._json(200, payload, {"X-Echo": "true"})

        def do_POST(self):  # noqa: N802
            path, _ = self._parts()
            if path == "/echo":
                self._echo()
                return
            raw = self._read_body()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"error": "invalid JSON"})
                return
            if path == "/login":
                if data.get("email") == TEST_EMAIL and data.get("password") == TEST_PASSWORD:
                    with api.lock:
                        api.state["seq"] += 1
                        seq = api.state["seq"]
                        token = f"tok-{seq:04d}-secret"
                        user = {"id": 7, "name": "Test User"}
                        api.state["tokens"][token] = user
                    self._json(200, {
                        "token": token,
                        "user": user,
                        "expires_in": 3600,
                        "roles": ["buyer", "tester"],
                        "active": True,
                        "score": 9.5,
                        "nothing": None,
                    }, {"X-Session": "sess-123", "X-Request-Id": "req-login"})
                    return
                self._json(401, {"error": "invalid credentials"})
                return
            if path == "/orders":
                if self._auth() is None:
                    self._json(401, {"error": "unauthorized"})
                    return
                sku = data.get("sku")
                quantity = data.get("quantity")
                if not isinstance(sku, str) or not sku or not isinstance(quantity, int) or isinstance(quantity, bool):
                    self._json(422, {"error": "bad order"})
                    return
                with api.lock:
                    api.state["seq"] += 1
                    order_id = f"ord-{api.state['seq']}"
                    order = {"id": order_id, "sku": sku, "quantity": quantity, "customer_id": data.get("customer_id"), "status": "created"}
                    api.state["orders"][order_id] = order
                self._json(201, {"order": order, "created": True}, {"X-Order-Id": order_id})
                return
            self._json(404, {"error": "not found"})

        def do_HEAD(self):  # noqa: N802
            path, _ = self._parts()
            if path == "/echo":
                self._echo()
                return
            self._send(404, b"", extra={})

        def do_DELETE(self):  # noqa: N802
            path, _ = self._parts()
            if path == "/echo":
                self._echo()
                return
            if path.startswith("/orders/"):
                if self._auth() is None:
                    self._json(401, {"error": "unauthorized"})
                    return
                order_id = path.split("/", 2)[2]
                with api.lock:
                    removed = api.state["orders"].pop(order_id, None)
                if removed is None:
                    self._json(404, {"error": "not found"})
                    return
                self._send(204, b"")
                return
            self._json(404, {"error": "not found"})

    return Handler


class HookServer:
    """Local webhook receiver. Responds with queued status codes (default 200)."""

    def __init__(self, statuses=None):
        self.requests: list[dict] = []
        self.statuses = list(statuses or [])
        self.default_status = 200
        self.lock = threading.Lock()
        self.server = QuietServer(("127.0.0.1", 0), _hook_handler(self))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/hook"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def count(self) -> int:
        with self.lock:
            return len(self.requests)


def _hook_handler(hook: HookServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "JourneywatchHook/1.0"
        sys_version = ""

        def log_message(self, fmt, *args):
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            with hook.lock:
                status = hook.statuses.pop(0) if hook.statuses else hook.default_status
                hook.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                    "status": status,
                })
            reply = b'{"ok":true}' if 200 <= status < 300 else b'{"ok":false}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    return Handler


def make_raw_check(steps, **overrides) -> dict:
    check = {
        "version": 1,
        "name": "demo-check",
        "description": "Synthetic test journey",
        "timeout_seconds": 2,
        "interval_seconds": 60,
    }
    check.update(overrides)
    check["steps"] = steps
    return check


def make_check(steps, **overrides) -> dict:
    return normalize_check(make_raw_check(steps, **overrides))


def make_step(step_id: str, url: str, **overrides) -> dict:
    step = {"id": step_id, "url": url}
    step.update(overrides)
    return step


def fake_run(check_name: str, ok: bool, finished_at: str, *, failed_step=None, error=None, step_id="step") -> dict:
    return {
        "watermark": "llnzfr",
        "tool": "journeywatch",
        "version": "1.0.0",
        "check": check_name,
        "ok": ok,
        "started_at": finished_at,
        "finished_at": finished_at,
        "duration_ms": 12.5,
        "failed_step": None if ok else (failed_step or step_id),
        "error": None if ok else (error or "boom"),
        "tags": [],
        "steps": [{
            "id": step_id,
            "name": step_id,
            "method": "GET",
            "url_template": "http://example.test/health",
            "ok": ok,
            "skipped": False,
            "status_code": 200 if ok else 503,
            "duration_ms": 5.0,
            "error": None if ok else (error or "boom"),
            "response_bytes": 12,
            "extracted": [],
        }],
    }


def http_get(url: str, timeout: float = 5.0):
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, dict(response.headers.items()), response.read()


def http_request(url: str, method: str = "GET", data: bytes | None = None, timeout: float = 5.0):
    request = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as err:
        body = err.read()
        headers = dict(err.headers.items()) if err.headers else {}
        err.close()
        return err.code, headers, body
