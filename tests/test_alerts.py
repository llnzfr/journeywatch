import hashlib
import hmac
import json
import socket
import tempfile
import unittest
from pathlib import Path

from journeywatch.alerts import (
    AlertConfigError,
    build_alert_payload,
    deliver_webhook,
    dispatch_pending,
    resolve_webhook,
    sign_payload,
)
from journeywatch.storage import Store
from tests.helpers import HookServer, TestAPI, fake_run, make_check, make_step


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def manual_signature(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


class SigningTests(unittest.TestCase):
    def test_sign_payload_matches_manual_hmac(self):
        timestamp = 1766839200
        body = b'{"event":"check.failed","check":{"name":"demo"}}'
        expected = manual_signature("super-secret", str(timestamp), body)
        self.assertEqual(sign_payload("super-secret", timestamp, body), expected)
        self.assertTrue(expected.startswith("sha256="))
        self.assertEqual(len(expected), 7 + 64)
        self.assertRegex(expected[7:], r"^[0-9a-f]{64}$")

    def test_signature_changes_with_inputs(self):
        timestamp = 1766839200
        body = b'{"a":1}'
        base = sign_payload("secret", timestamp, body)
        self.assertNotEqual(base, sign_payload("secret", timestamp + 1, body))
        self.assertNotEqual(base, sign_payload("secret", timestamp, b'{"a":2}'))
        self.assertNotEqual(base, sign_payload("other-secret", timestamp, body))
        self.assertNotEqual(base, sign_payload("secret", str(timestamp), body + b" "))

    def test_signature_with_unicode(self):
        timestamp = "1766839200"
        body = json.dumps({"name": "café"}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(sign_payload("sëcret", timestamp, body), manual_signature("sëcret", timestamp, body))


class ResolveWebhookTests(unittest.TestCase):
    def test_missing_config(self):
        with self.assertRaises(AlertConfigError):
            resolve_webhook(None, {})
        with self.assertRaises(AlertConfigError):
            resolve_webhook({}, {})

    def test_literal_url_and_secret(self):
        config = {"url": "http://127.0.0.1:9999/hook", "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2}
        url, secret, timeout = resolve_webhook(config, {"JW_HOOK_SECRET": "s3cret-value"})
        self.assertEqual(url, "http://127.0.0.1:9999/hook")
        self.assertEqual(secret, "s3cret-value")
        self.assertEqual(timeout, 2.0)

    def test_url_env_placeholder_and_default(self):
        config = {"url": "${JW_HOOK_URL}", "secret_env": "JW_HOOK_SECRET"}
        url, _, _ = resolve_webhook(config, {"JW_HOOK_URL": "https://hooks.example.test/jw?token=abc", "JW_HOOK_SECRET": "x"})
        self.assertEqual(url, "https://hooks.example.test/jw?token=abc")
        config = {"url": "${JW_HOOK_URL:-http://127.0.0.1:7777/hook}", "secret_env": "JW_HOOK_SECRET"}
        url, _, timeout = resolve_webhook(config, {"JW_HOOK_SECRET": "x"})
        self.assertEqual(url, "http://127.0.0.1:7777/hook")
        self.assertEqual(timeout, 5.0)

    def test_missing_url_env_mentions_variable_not_secret(self):
        config = {"url": "${JW_HOOK_URL}", "secret_env": "JW_HOOK_SECRET"}
        with self.assertRaises(AlertConfigError) as ctx:
            resolve_webhook(config, {"JW_HOOK_SECRET": "must-not-leak"})
        self.assertIn("JW_HOOK_URL", str(ctx.exception))
        self.assertNotIn("must-not-leak", str(ctx.exception))

    def test_missing_or_empty_secret(self):
        config = {"url": "http://127.0.0.1:9999/hook", "secret_env": "JW_HOOK_SECRET"}
        for env in ({}, {"JW_HOOK_SECRET": ""}):
            with self.subTest(env=env), self.assertRaises(AlertConfigError) as ctx:
                resolve_webhook(config, env)
            self.assertIn("JW_HOOK_SECRET", str(ctx.exception))

    def test_non_http_url_rejected(self):
        config = {"url": "ftp://example.test/hook", "secret_env": "JW_HOOK_SECRET"}
        with self.assertRaises(AlertConfigError):
            resolve_webhook(config, {"JW_HOOK_SECRET": "x"})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.hook = HookServer().start()
        self.addCleanup(self.hook.stop)
        self.secret = "hook-secret-value-123"
        self.env = {"JW_HOOK_SECRET": self.secret}
        self.webhook = {"url": self.hook.url, "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2}

    def test_signed_delivery_headers_and_body(self):
        payload_json = '{"event":"check.failed","n":1}'
        ok, error = deliver_webhook(payload_json, self.webhook, self.env, event="check.failed")
        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertEqual(self.hook.count(), 1)
        request = self.hook.requests[0]
        headers = request["headers"]
        self.assertEqual(request["path"], "/hook")
        self.assertEqual(request["body"], payload_json.encode("utf-8"))
        self.assertEqual(headers["content-type"], "application/json; charset=utf-8")
        self.assertEqual(headers["x-journeywatch-event"], "check.failed")
        self.assertEqual(headers["x-journeywatch-timestamp"], headers["x-journeywatch-timestamp"])
        timestamp = headers["x-journeywatch-timestamp"]
        self.assertTrue(timestamp.isdigit())
        expected = manual_signature(self.secret, timestamp, request["body"])
        self.assertEqual(headers["x-journeywatch-signature"], expected)
        self.assertTrue(headers["user-agent"].startswith("journeywatch/"))
        self.assertNotIn(self.secret, request["body"].decode("utf-8"))
        self.assertNotIn(self.secret, headers["x-journeywatch-signature"])

    def test_non_2xx_response_is_failure(self):
        ok, error = deliver_webhook('{"event":"check.failed"}', {**self.webhook}, self.env, event="check.failed")
        self.hook.default_status = 500
        ok, error = deliver_webhook('{"event":"check.failed"}', self.webhook, self.env, event="check.failed")
        self.assertFalse(ok)
        self.assertEqual(error, "webhook returned HTTP 500")
        self.assertNotIn(self.secret, error)

    def test_201_counts_as_delivered(self):
        self.hook.default_status = 201
        ok, error = deliver_webhook('{"event":"check.resolved"}', self.webhook, self.env, event="check.resolved")
        self.assertTrue(ok)
        self.assertIsNone(error)

    def test_missing_secret_does_not_call_hook(self):
        ok, error = deliver_webhook('{"event":"check.failed"}', self.webhook, {}, event="check.failed")
        self.assertFalse(ok)
        self.assertIn("JW_HOOK_SECRET", error)
        self.assertEqual(self.hook.count(), 0)

    def test_unreachable_hook_error_is_sanitized(self):
        port = free_port()
        secret = "super-secret-hook-token"
        url = f"http://user:pass@127.0.0.1:{port}/hook"
        config = {"url": url, "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 1}
        ok, error = deliver_webhook("{}", config, {"JW_HOOK_SECRET": secret}, event="check.failed")
        self.assertFalse(ok)
        self.assertTrue(error.startswith("webhook request failed:"))
        self.assertNotIn(secret, error)
        self.assertNotIn("user:pass", error)
        self.assertLess(len(error), 260)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(str(Path(self.tmp.name) / "jw.db"))
        self.hook = HookServer().start()
        self.addCleanup(self.hook.stop)
        self.secret = "dispatch-secret-value"
        self.env = {"JW_HOOK_SECRET": self.secret}
        self.webhook = {"url": self.hook.url, "secret_env": "JW_HOOK_SECRET", "timeout_seconds": 2}
        self.check = make_check([make_step("step", "http://example.test/")], failure_threshold=1)

    def trigger_alert(self):
        transition = self.store.record_run(self.check, fake_run("demo-check", False, "2026-12-27T10:00:00Z", error="boom"))
        return transition["alert"]["id"]

    def test_no_webhook_config_returns_empty(self):
        self.trigger_alert()
        self.assertEqual(dispatch_pending(self.store, None, self.env), [])
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 0)

    def test_dispatch_delivers_once_and_marks_alert(self):
        alert_id = self.trigger_alert()
        results = dispatch_pending(self.store, self.webhook, self.env)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], alert_id)
        self.assertTrue(results[0]["delivered"])
        self.assertIsNone(results[0]["error"])
        self.assertEqual(self.hook.count(), 1)
        request = self.hook.requests[0]
        payload = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(payload["event"], "check.failed")
        self.assertEqual(payload["check"]["name"], "demo-check")
        self.assertEqual(payload["state"]["status"], "down")
        self.assertEqual(payload["state"]["previous_status"], "pending")
        self.assertEqual(payload["run"]["failed_step"], "step")
        self.assertEqual(request["headers"]["x-journeywatch-event"], payload["event"])
        timestamp = request["headers"]["x-journeywatch-timestamp"]
        self.assertEqual(request["headers"]["x-journeywatch-signature"], manual_signature(self.secret, timestamp, request["body"]))
        stored = self.store.list_alerts()[0]
        self.assertEqual(stored["status"], "delivered")
        self.assertEqual(stored["attempts"], 1)
        self.assertEqual(stored["delivered_at"], stored["delivered_at"])
        self.assertIsNotNone(stored["delivered_at"])
        self.assertIsNone(stored["last_error"])
        self.assertEqual(dispatch_pending(self.store, self.webhook, self.env), [])
        self.assertEqual(self.hook.count(), 1)

    def test_dispatch_retries_after_failure(self):
        alert_id = self.trigger_alert()
        self.hook.default_status = 500
        first = dispatch_pending(self.store, self.webhook, self.env)
        self.assertEqual(len(first), 1)
        self.assertFalse(first[0]["delivered"])
        self.assertEqual(first[0]["error"], "webhook returned HTTP 500")
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["id"], alert_id)
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 1)
        self.assertEqual(alert["last_error"], "webhook returned HTTP 500")
        self.hook.default_status = 200
        second = dispatch_pending(self.store, self.webhook, self.env)
        self.assertTrue(second[0]["delivered"])
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(alert["attempts"], 2)
        self.assertIsNone(alert["last_error"])
        self.assertEqual(self.hook.count(), 2)

    def test_dispatch_pending_alert_when_secret_missing(self):
        self.trigger_alert()
        results = dispatch_pending(self.store, self.webhook, {})
        self.assertFalse(results[0]["delivered"])
        self.assertIn("JW_HOOK_SECRET", results[0]["error"])
        alert = self.store.list_alerts()[0]
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 1)
        self.assertIn("JW_HOOK_SECRET", alert["last_error"])
        self.assertEqual(self.hook.count(), 0)

    def test_dispatch_does_not_store_hook_secret(self):
        self.trigger_alert()
        dispatch_pending(self.store, self.webhook, self.env)
        raw_db = Path(self.store.path).read_bytes()
        self.assertNotIn(self.secret.encode("utf-8"), raw_db)

    def test_alert_payload_builder_shape(self):
        result = fake_run("demo-check", True, "2026-12-27T10:00:00Z")
        state = {"status": "up", "status_since": "2026-12-27T10:00:00Z", "consecutive_failures": 0,
                 "consecutive_successes": 2, "event": "check.resolved"}
        payload = build_alert_payload(self.check, result, run_id=7, previous_status="down", state=state)
        self.assertEqual(payload["event"], "check.resolved")
        self.assertEqual(payload["run"]["id"], 7)
        self.assertEqual(payload["state"]["previous_status"], "down")
        self.assertEqual(payload["check"]["name"], "demo-check")
        self.assertEqual(payload["steps"][0]["id"], "step")
        self.assertEqual(payload["watermark"], "llnzfr")


if __name__ == "__main__":
    unittest.main()
