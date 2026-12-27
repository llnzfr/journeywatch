import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from journeywatch.dashboard import create_server
from journeywatch.storage import Store
from journeywatch.util import utc_now_iso
from tests.helpers import fake_run, http_request, make_check, make_step


class FakeScheduler:
    def __init__(self, reload_errors=None):
        self.reload_errors = reload_errors or []
        self.snapshot_calls = 0

    def snapshot(self):
        self.snapshot_calls += 1
        return {
            "running": True,
            "loaded": True,
            "checks": [{"name": "up-check", "interval_seconds": 60.0, "next_due_seconds": 12.5, "in_flight": False}],
            "reload_errors": list(self.reload_errors),
        }


class DashboardTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Store(str(Path(cls.tmp.name) / "jw.db"))
        cls.up = make_check([make_step("ping", "http://example.test/health")], name="up-check", description="Healthy <journey>", tags=["alpha"], failure_threshold=1)
        cls.down = make_check([make_step("ping", "http://example.test/health")], name="down-check", description="Failing journey", failure_threshold=1)
        cls.store.register_check(cls.up, filename="up.json")
        cls.store.register_check(cls.down, filename="down.json")
        t = time.time()
        cls.store.record_run(cls.up, fake_run("up-check", True, utc_now_iso(t - 600), step_id="ping"), now=t - 600)
        cls.store.record_run(cls.up, fake_run("up-check", True, utc_now_iso(t - 60), step_id="ping"), now=t - 60)
        cls.store.record_run(cls.down, fake_run("down-check", False, utc_now_iso(t - 30), failed_step="ping", error="<script>alert(1)</script> boom"), now=t - 30)
        cls.scheduler = FakeScheduler(reload_errors=[{"file": "broken.yaml", "error": "version must be 1"}])
        cls.server = create_server(cls.store, cls.scheduler, host="127.0.0.1", port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.tmp.cleanup()

    def get_json(self, path):
        status, headers, body = http_request(self.base + path)
        return status, headers, json.loads(body.decode("utf-8")) if body else None


class DashboardReadTests(DashboardTestBase):
    def test_health_endpoint_and_headers(self):
        status, headers, data = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["ok"], True)
        self.assertEqual(data["service"], "journeywatch")
        self.assertEqual(data["version"], "1.0.0")
        self.assertEqual(data["watermark"], "llnzfr")
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered["content-type"], "application/json; charset=utf-8")
        self.assertEqual(lowered["cache-control"], "no-store")
        self.assertEqual(lowered["x-content-type-options"], "nosniff")
        self.assertEqual(lowered["x-frame-options"], "DENY")
        self.assertEqual(lowered["referrer-policy"], "no-referrer")
        csp = lowered["content-security-policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'unsafe-inline'", csp)

    def test_index_html(self):
        status, headers, body = http_request(self.base + "/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertTrue(lowered["content-type"].startswith("text/html"))
        self.assertIn("content-security-policy", lowered)
        self.assertIn("journeywatch", html)
        self.assertIn("Journeys", html)
        self.assertIn('id="checks-body"', html)
        self.assertIn('id="history-panel"', html)
        self.assertIn("journeywatch 1.0.0", html)
        self.assertNotIn("__VERSION__", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("innerHTML", html)
        self.assertIn("textContent", html)

    def test_index_html_via_index_path(self):
        status, _, body = http_request(self.base + "/index.html")
        self.assertEqual(status, 200)
        self.assertEqual(body, http_request(self.base + "/")[2])

    def test_favicon_no_content(self):
        status, _, body = http_request(self.base + "/favicon.ico")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")

    def test_unknown_path_returns_json_404(self):
        status, headers, data = self.get_json("/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(data, {"error": "not found"})
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered["cache-control"], "no-store")

    def test_unknown_root_path_returns_404(self):
        status, headers, body = http_request(self.base + "/missing")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"], "not found")


class DashboardApiTests(DashboardTestBase):
    def test_status_payload(self):
        status, _, data = self.get_json("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(data["watermark"], "llnzfr")
        self.assertEqual(data["tool"], "journeywatch")
        self.assertEqual(data["version"], "1.0.0")
        self.assertEqual(data["window_hours"], 24.0)
        self.assertRegex(data["generated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual([c["name"] for c in data["checks"]], ["down-check", "up-check"])
        by_name = {c["name"]: c for c in data["checks"]}
        self.assertEqual(by_name["up-check"]["status"], "up")
        self.assertEqual(by_name["up-check"]["uptime_pct"], 100.0)
        self.assertEqual(by_name["up-check"]["runs_in_window"], 2)
        self.assertEqual(by_name["up-check"]["ok_runs_in_window"], 2)
        self.assertEqual(by_name["up-check"]["tags"], ["alpha"])
        self.assertTrue(by_name["up-check"]["last_ok"])
        self.assertEqual(by_name["down-check"]["status"], "down")
        self.assertEqual(by_name["down-check"]["uptime_pct"], 0.0)
        self.assertFalse(by_name["down-check"]["last_ok"])
        self.assertIn("<script>", by_name["down-check"]["last_error"])
        self.assertEqual(by_name["down-check"]["pending_alerts"], 1)
        self.assertEqual(data["pending_alerts"], 1)
        self.assertTrue(data["scheduler"]["running"])
        self.assertEqual(data["scheduler"]["reload_errors"], [{"file": "broken.yaml", "error": "version must be 1"}])
        self.assertGreaterEqual(self.scheduler.snapshot_calls, 1)
        self.assertNotIn(self.store.path, json.dumps(data))

    def test_status_window_parameter(self):
        status, _, data = self.get_json("/api/status?window_hours=1")
        self.assertEqual(status, 200)
        self.assertEqual(data["window_hours"], 1.0)
        by_name = {c["name"]: c for c in data["checks"]}
        self.assertEqual(by_name["up-check"]["runs_in_window"], 2)
        self.assertEqual(by_name["down-check"]["runs_in_window"], 1)
        status, _, data = self.get_json("/api/status?window_hours=720")
        self.assertEqual(status, 200)

    def test_status_invalid_window_parameters(self):
        for value in ("0", "-1", "721", "abc", "nan"):
            with self.subTest(value=value):
                status, _, data = self.get_json("/api/status?window_hours=" + value)
                self.assertEqual(status, 400)
                self.assertIn("window_hours", data["error"])
                self.assertNotIn("Traceback", data["error"])

    def test_history_for_check(self):
        status, _, data = self.get_json("/api/history?check=up-check")
        self.assertEqual(status, 200)
        self.assertEqual(data["check"], "up-check")
        self.assertEqual(data["limit"], 50)
        runs = data["runs"]
        self.assertEqual(len(runs), 2)
        self.assertEqual([run["id"] for run in runs], [2, 1])
        self.assertTrue(all(run["check"] == "up-check" for run in runs))
        self.assertEqual(runs[0]["steps"][0]["id"], "ping")
        limited = self.get_json("/api/history?check=up-check&limit=1")[2]
        self.assertEqual(len(limited["runs"]), 1)
        self.assertEqual(limited["limit"], 1)

    def test_history_without_check_and_limits(self):
        status, _, data = self.get_json("/api/history")
        self.assertEqual(status, 200)
        self.assertIsNone(data["check"])
        self.assertEqual(len(data["runs"]), 3)
        self.assertEqual([run["id"] for run in data["runs"]], [3, 2, 1])
        self.assertEqual(len(self.get_json("/api/history?limit=2")[2]["runs"]), 2)
        self.assertEqual(len(self.get_json("/api/history?limit=500")[2]["runs"]), 3)

    def test_history_errors(self):
        status, _, data = self.get_json("/api/history?check=nope")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"], "unknown check")
        for value in ("0", "501", "abc", "-3"):
            with self.subTest(value=value):
                status, _, data = self.get_json("/api/history?limit=" + value)
                self.assertEqual(status, 400)
                self.assertIn("limit", data["error"])

    def test_alerts_endpoint(self):
        status, _, data = self.get_json("/api/alerts")
        self.assertEqual(status, 200)
        alerts = data["alerts"]
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["event"], "check.failed")
        self.assertEqual(alert["check"], "down-check")
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 0)
        self.assertIsNone(alert["delivered_at"])
        self.assertEqual(alert["payload"]["state"]["status"], "down")
        self.assertEqual(alert["payload"]["run"]["failed_step"], "ping")
        self.assertEqual(alert["payload"]["check"]["name"], "down-check")

    def test_alerts_filter_and_errors(self):
        status, _, data = self.get_json("/api/alerts?check=down-check&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["alerts"]), 1)
        status, _, data = self.get_json("/api/alerts?check=up-check")
        self.assertEqual(status, 200)
        self.assertEqual(data["alerts"], [])
        status, _, data = self.get_json("/api/alerts?check=nope")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"], "unknown check")
        for value in ("0", "501", "abc"):
            with self.subTest(value=value):
                status, _, data = self.get_json("/api/alerts?limit=" + value)
                self.assertEqual(status, 400)

    def test_html_and_json_do_not_leak_secret_like_fields(self):
        status, _, data = self.get_json("/api/status")
        text = json.dumps(data)
        self.assertNotIn("password", text.lower())
        self.assertNotIn("secret", text.lower())
        self.assertNotIn(self.store.path, text)
        _, _, html = http_request(self.base + "/")
        self.assertNotIn(self.store.path, html.decode("utf-8"))


class DashboardMethodTests(DashboardTestBase):
    def test_write_methods_are_rejected(self):
        for method, path in (("POST", "/"), ("PUT", "/api/status"), ("PATCH", "/api/alerts"), ("DELETE", "/api/history"), ("OPTIONS", "/"), ("POST", "/api/health")):
            with self.subTest(method=method, path=path):
                status, headers, body = http_request(self.base + path, method=method, data=b"{}")
                self.assertEqual(status, 405)
                lowered = {k.lower(): v for k, v in headers.items()}
                self.assertEqual(lowered.get("allow"), "GET")
                self.assertEqual(json.loads(body)["error"], "method not allowed; the dashboard is read-only")

    def test_head_is_rejected_without_body(self):
        status, headers, body = http_request(self.base + "/api/health", method="HEAD")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")

    def test_post_does_not_mutate_store(self):
        before = len(self.store.history())
        status, _, _ = http_request(self.base + "/api/history", method="POST", data=b'{"check":"up-check"}')
        self.assertEqual(status, 405)
        self.assertEqual(len(self.store.history()), before)


class DashboardNoSchedulerTests(unittest.TestCase):
    def test_status_without_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "jw.db"))
            server = create_server(store, None, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}"
                status, _, body = http_request(base + "/api/status")
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual(data["checks"], [])
                self.assertEqual(data["pending_alerts"], 0)
                self.assertEqual(data["scheduler"], {"running": False, "loaded": True, "checks": [], "reload_errors": []})
                status, _, body = http_request(base + "/api/history?check=anything")
                self.assertEqual(status, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
