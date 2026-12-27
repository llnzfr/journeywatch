#!/usr/bin/env python3
"""Tiny stateful demo API used by the journeywatch examples and local demo.

Standard library only. State lives in memory and resets when the process stops.
Run:  python examples/demo_api.py --port 8089
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

STATE = {"tokens": {}, "orders": {}, "seq": 1000, "requests": 0}
LOCK = threading.Lock()
DEMO_EMAIL = "demo@example.test"


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "JourneywatchDemoAPI/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        return

    def _next_request_id(self) -> str:
        with LOCK:
            STATE["requests"] += 1
            return f"req-{STATE['requests']:04d}"

    def _send(self, code: int, body: bytes = b"", content_type: str = "application/json; charset=utf-8", extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", self._next_request_id())
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, payload, extra: dict | None = None):
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self._send(code, body, extra=extra)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ValueError("bad content length")
        if length <= 0:
            return {}
        if length > 100_000:
            raise ValueError("payload too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("invalid JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _path(self) -> str:
        return urlsplit(self.path).path

    def _auth_user(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None
        token = header[7:].strip()
        with LOCK:
            return STATE["tokens"].get(token)

    def do_GET(self):  # noqa: N802
        path = self._path()
        if path == "/health":
            self._json(200, {"status": "ok", "service": "demo-shop", "version": "1.0"})
            return
        if path == "/redirect/health":
            self._send(302, b"", extra={"Location": "/health"})
            return
        if path.startswith("/orders/"):
            user = self._auth_user()
            if user is None:
                self._json(401, {"error": "unauthorized"})
                return
            order_id = path.split("/", 2)[2]
            with LOCK:
                order = STATE["orders"].get(order_id)
                order = dict(order) if order and order.get("status") != "deleted" else None
            if order is None:
                self._json(404, {"error": "order not found"})
                return
            self._json(200, {"order": order})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = self._path()
        if path == "/login":
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            expected_password = os.environ.get("DEMO_PASSWORD", "demo-password")
            if data.get("email") != DEMO_EMAIL or data.get("password") != expected_password:
                self._json(401, {"error": "invalid credentials"})
                return
            token = "demo-token-" + secrets.token_hex(8)
            user = {"id": 42, "email": DEMO_EMAIL}
            with LOCK:
                STATE["tokens"][token] = dict(user)
            self._json(200, {"token": token, "user": user, "expires_in": 3600})
            return
        if path == "/orders":
            user = self._auth_user()
            if user is None:
                self._json(401, {"error": "unauthorized"})
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            customer_id = data.get("customer_id")
            sku = data.get("sku")
            quantity = data.get("quantity")
            if not isinstance(customer_id, (str, int)) or not isinstance(sku, str) or not sku.strip():
                self._json(422, {"error": "customer_id and sku are required"})
                return
            if not isinstance(quantity, int) or isinstance(quantity, bool) or not (1 <= quantity <= 10):
                self._json(422, {"error": "quantity must be an integer between 1 and 10"})
                return
            with LOCK:
                STATE["seq"] += 1
                order_id = f"ord-{STATE['seq']}"
                order = {
                    "id": order_id,
                    "customer_id": str(customer_id),
                    "sku": sku,
                    "quantity": quantity,
                    "status": "created",
                }
                STATE["orders"][order_id] = order
            self._json(201, {"order": order, "created": True}, extra={"X-Order-Id": order_id})
            return
        self._json(404, {"error": "not found"})

    def do_DELETE(self):  # noqa: N802
        path = self._path()
        if path.startswith("/orders/"):
            if self._auth_user() is None:
                self._json(401, {"error": "unauthorized"})
                return
            order_id = path.split("/", 2)[2]
            with LOCK:
                order = STATE["orders"].get(order_id)
                if order is not None and order.get("status") != "deleted":
                    order["status"] = "deleted"
                    found = True
                else:
                    found = False
            if not found:
                self._json(404, {"error": "order not found"})
                return
            self._send(204, b"")
            return
        self._json(404, {"error": "not found"})


def make_server(host: str = "127.0.0.1", port: int = 8089) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), DemoHandler)
    server.daemon_threads = True
    return server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Local demo API for journeywatch examples")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8089)
    args = parser.parse_args(argv)
    try:
        server = make_server(args.host, args.port)
    except OSError as exc:
        print(f"demo_api: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2
    host, port = server.server_address[0], server.server_address[1]
    print(f"journeywatch demo API listening on http://{host}:{port}", flush=True)
    print(f"demo login: {DEMO_EMAIL} / password from $DEMO_PASSWORD (default: demo-password)", flush=True)
    print("press Ctrl+C to stop", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\ndemo_api: stopping", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
